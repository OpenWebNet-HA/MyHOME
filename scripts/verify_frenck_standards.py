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

Inline suppression syntax (safe under Ruff 0.16.7 + RUF100 + ``ruff --fix``):
  - Python / YAML / text: ``# frenck-ignore: FRENCK-STY-01 - reason``
    (or wildcard ``# frenck-ignore`` / ``# frenck-ignore: FRENCK``).
    When combining with a Ruff suppression on the same line, ALWAYS place
    ``# frenck-ignore: ...`` BEFORE ``# noqa: ...`` so ``ruff --fix`` never
    strips it as trailing ``# noqa`` prose.
  - JavaScript: ``// frenck-ignore: FRENCK-STY-07 - reason`` or
    ``/* frenck-ignore: FRENCK-STY-07 */``.
"""
from __future__ import annotations

import argparse
import ast
import bisect
import gzip
import importlib.util
import io
import itertools
import json
import multiprocessing
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
import threading
import time
import tokenize
import zlib
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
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

# Per-platform table of active Home Assistant base-entity `_attr_*` properties
# (verified against HA Core base classes; intentionally excludes removed legacy
# properties such as LightEntity.color_temp and prevents cross-platform FPs such
# as CoverEntity.is_open / SensorEntity.mode / LightEntity.options).
HA_ENTITY_BASE_ATTR_PROPS: Final[dict[str, frozenset[str]]] = {
    "Entity": frozenset(
        {
            "assumed_state",
            "attribution",
            "available",
            "capability_attributes",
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
            "translation_placeholders",
            "unique_id",
            "unit_of_measurement",
        }
    ),
    "RestoreEntity": frozenset(),
    "CoordinatorEntity": frozenset(),
    "AlarmControlPanelEntity": frozenset(
        {
            "alarm_state",
            "changed_by",
            "code_arm_required",
            "code_format",
        }
    ),
    "BinarySensorEntity": frozenset({"is_on"}),
    "ButtonEntity": frozenset(),
    "ClimateEntity": frozenset(
        {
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
            "precision",
            "preset_mode",
            "preset_modes",
            "swing_horizontal_mode",
            "swing_horizontal_modes",
            "swing_mode",
            "swing_modes",
            "target_humidity",
            "target_humidity_step",
            "target_temperature",
            "target_temperature_high",
            "target_temperature_low",
            "target_temperature_step",
            "temperature_unit",
        }
    ),
    "CoverEntity": frozenset(
        {
            "current_cover_position",
            "current_cover_tilt_position",
            "is_closed",
            "is_closing",
            "is_opening",
            "supported_speeds",
        }
    ),
    "EventEntity": frozenset({"event_types"}),
    "LightEntity": frozenset(
        {
            "brightness",
            "color_mode",
            "color_temp_kelvin",
            "effect",
            "effect_list",
            "hs_color",
            "is_on",
            "max_color_temp_kelvin",
            "min_color_temp_kelvin",
            "rgb_color",
            "rgbw_color",
            "rgbww_color",
            "supported_color_modes",
            "xy_color",
        }
    ),
    "LockEntity": frozenset(
        {
            "changed_by",
            "code_format",
            "is_jammed",
            "is_locked",
            "is_locking",
            "is_open",
            "is_opening",
            "is_unlocking",
        }
    ),
    "MediaPlayerEntity": frozenset(
        {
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
            "media_image_hash",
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
        }
    ),
    "NumberEntity": frozenset(
        {
            "mode",
            "native_max_value",
            "native_min_value",
            "native_step",
            "native_unit_of_measurement",
            "native_value",
        }
    ),
    "SelectEntity": frozenset({"current_option", "options"}),
    "SensorEntity": frozenset(
        {
            "last_reset",
            "native_unit_of_measurement",
            "native_value",
            "options",
            "state_class",
            "suggested_display_precision",
            "suggested_unit_of_measurement",
        }
    ),
    "SwitchEntity": frozenset({"is_on"}),
    "UpdateEntity": frozenset(
        {
            "auto_update",
            "display_precision",
            "in_progress",
            "installed_version",
            "latest_version",
            "release_summary",
            "release_url",
            "title",
            "update_percentage",
        }
    ),
}
HA_BASE_ENTITY_ATTR_PROPS: Final[frozenset[str]] = frozenset().union(
    *HA_ENTITY_BASE_ATTR_PROPS.values()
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

# Known non-StrEnum Home Assistant Enum classes safe for identity checks (`is` / `is not`).
# StrEnum subclasses (Platform, HVACMode, SensorDeviceClass, FlowResultType, etc.) are
# intentionally excluded because comparing plain `str` values (e.g. State.state,
# RegistryEntry.domain, config dicts) with `is` silently returns False at runtime.
HA_ENUM_CLASSES: Final[frozenset[str]] = frozenset(
    {
        "ConfigEntryState",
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

_FRENCK_IGNORE_RE: Final = re.compile(
    r"(?:#|//|/\*|\{#[-+]?)[ \t]*frenck-ignore(?![A-Za-z0-9_-])(?P<colon>[ \t]*:)?",
    re.IGNORECASE,
)
_FRENCK_CODE_LIST_RE: Final = re.compile(
    r"[ \t]*(FRENCK(?:-[A-Za-z0-9]+)*(?:[ \t]*,[ \t]*FRENCK(?:-[A-Za-z0-9]+)*)*)",
    re.IGNORECASE,
)
_NOQA_DIRECTIVE_RE: Final = re.compile(
    r"#[ \t]*noqa(?![A-Za-z0-9_-])(?P<colon>[ \t]*:)?",
    re.IGNORECASE,
)
_RUFF_CODE_LIST_RE: Final = re.compile(
    r"[ \t]*([A-Za-z]+[0-9]+(?:[ \t]*,[ \t]*[A-Za-z]+[0-9]+|[ \t]+[A-Z]+[0-9]+)*)"
)
_JS_PRIVATE_IDENT_RE: Final = re.compile(r"^#[A-Za-z_$][\w$]*\s*(?:[=;(,)]|$)")


def _extract_yaml_comments_by_line(raw_text: str) -> dict[int, str] | None:
    """Return ``{1-based lineno: comment_text}`` using PyYAML's lexer, or ``None`` on syntax error."""
    try:
        tokens = list(yaml.scan(raw_text))
    except yaml.YAMLError:
        return None
    line_starts: list[int] = []
    off = 0
    for chunk in raw_text.splitlines(keepends=True):
        line_starts.append(off)
        off += len(chunk)
    if not line_starts:
        line_starts.append(0)

    comments: dict[int, list[str]] = {}
    prev_end = 0

    def _scan_gap(start: int, end: int) -> None:
        if end <= start:
            return
        gap = raw_text[start:end]
        if "#" not in gap:
            return
        offset = start
        for chunk in gap.splitlines(keepends=True):
            h = chunk.find("#")
            if h != -1:
                line_no = bisect.bisect_right(line_starts, offset)
                comments.setdefault(line_no, []).append(chunk[h:].rstrip("\r\n"))
            offset += len(chunk)

    for tok in tokens:
        s = tok.start_mark.index
        e = tok.end_mark.index
        _scan_gap(prev_end, s)
        # PyYAML includes block-scalar header lines (e.g. `>- # comment\n`) inside the ScalarToken span
        if isinstance(tok, yaml.ScalarToken) and tok.style in (">", "|"):
            seg = raw_text[s:e]
            nl = seg.find("\n")
            hdr = seg if nl == -1 else seg[:nl]
            h = hdr.find("#")
            if h != -1 and (h == 0 or hdr[h - 1] in (" ", "\t")):
                line_no = tok.start_mark.line + 1
                comments.setdefault(line_no, []).append(hdr[h:].rstrip("\r\n"))
        if e > prev_end:
            prev_end = e
    _scan_gap(prev_end, len(raw_text))
    return {ln: "\n".join(parts) for ln, parts in comments.items()}


def _extract_yaml_single_line_comment(line: str) -> str:
    """Extract trailing YAML ``#`` comment from a single line without letting plain-scalar quotes spoof state."""
    n = len(line)
    i = 0
    in_quote: str | None = None
    at_value_start = True
    flow_depth = 0
    just_closed_node = False
    while i < n:
        ch = line[i]
        if in_quote is not None:
            if in_quote == "'":
                if ch == "'":
                    if i + 1 < n and line[i + 1] == "'":
                        i += 2
                        continue
                    in_quote = None
                    just_closed_node = True
                i += 1
                continue
            if ch == "\\":
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
                just_closed_node = True
            i += 1
            continue
        if ch in (" ", "\t"):
            i += 1
            continue
        if ch == "#":
            if i == 0 or line[i - 1] in (" ", "\t"):
                return line[i:]
            at_value_start = False
            just_closed_node = False
            i += 1
            continue
        if ch in ('"', "'"):
            if at_value_start:
                in_quote = ch
                at_value_start = False
            just_closed_node = False
            i += 1
            continue
        if ch in ("[", "{"):
            flow_depth += 1
            at_value_start = True
            just_closed_node = False
            i += 1
            continue
        if ch in ("]", "}"):
            flow_depth = max(0, flow_depth - 1)
            at_value_start = False
            just_closed_node = True
            i += 1
            continue
        if ch == "," and flow_depth > 0:
            at_value_start = True
            just_closed_node = False
            i += 1
            continue
        if ch == ":" and (
            i + 1 == n
            or line[i + 1] in (" ", "\t")
            or (flow_depth > 0 and (just_closed_node or line[i + 1] in (",", "]", "}")))
        ):
            at_value_start = True
            just_closed_node = False
            i += 1
            continue
        if at_value_start and ch in ("-", "?") and (i + 1 == n or line[i + 1] in (" ", "\t")):
            at_value_start = True
            just_closed_node = False
            i += 1
            continue
        if at_value_start and ch in ("!", "&"):
            j = i + 1
            while j < n and line[j] not in (" ", "\t", ",", "[", "]", "{", "}"):
                j += 1
            i = j
            just_closed_node = False
            continue
        at_value_start = False
        just_closed_node = False
        i += 1
    return ""


def _extract_comment_tail(
    line: str,
    *,
    allow_js_comment: bool = False,
    allow_hash_comment: bool = True,
    yaml_mode: bool = False,
) -> str:
    """Return actual comment segment(s) of ``line`` joined by ``\n``, ignoring string/regex literals.

    - JS mode (``allow_js_comment=True``): reuses ``_lex_js`` so regex literals (e.g. ``/a"b/``),
      template literals, bounded ``/* ... */`` block comments, ``//`` line comments, and JS
      private fields (``this.#field``) are all lexed accurately.
    - YAML mode (``yaml_mode=True``): quotes only start at YAML value-start boundaries (plain-scalar
      apostrophes/quotes never flip quote state), respects YAML ``''`` single-quote escapes, ``\"``
      double-quote escapes, and YAML 1.2 §6.8.1 (``#`` starts a comment only at col 0 or after space/tab).
    - Python/default mode: handles Python triple-quoted strings (``\"\"\"`` / ``'''``), single/double
      quoted strings with backslash escapes, and ``#`` comments.
    """
    if allow_js_comment:
        masked, line_comments, _ = _lex_js(line)
        segments: list[str] = list(line_comments.get(1, ()))
        if allow_hash_comment and "#" in masked:
            pos = 0
            while True:
                idx = masked.find("#", pos)
                if idx == -1:
                    break
                if (idx > 0 and masked[idx - 1] == ".") or (
                    _JS_PRIVATE_IDENT_RE.match(masked[idx:]) is not None
                ):
                    pos = idx + 1
                    continue
                segments.append(line[idx:])
                break
        return "\n".join(segments)

    if not allow_hash_comment:
        return ""

    if yaml_mode:
        return _extract_yaml_single_line_comment(line)

    n = len(line)
    i = 0
    in_quote: str | None = None
    while i < n:
        ch = line[i]
        if in_quote is not None:
            if ch == "\\":
                i += 2
                continue
            qlen = len(in_quote)
            if line[i : i + qlen] == in_quote:
                in_quote = None
                i += qlen
                continue
            i += 1
            continue
        if ch in ('"', "'"):
            if line[i : i + 3] == ch * 3:
                in_quote = ch * 3
                i += 3
                continue
            in_quote = ch
            i += 1
            continue
        if ch == "#":
            return line[i:]
        i += 1
    return ""


def _filter_yaml_findings(
    findings: list[Finding],
    raw_text: str,
    yaml_comments: Mapping[int, str] | None = None,
) -> list[Finding]:
    """Drop YAML findings suppressed by genuine inline ``# frenck-ignore`` comments."""
    if not findings or not raw_text or "frenck-ignore" not in raw_text.lower():
        return findings
    cmts = (
        yaml_comments
        if yaml_comments is not None
        else _extract_yaml_comments_by_line(raw_text)
    )
    if cmts is None:
        return _filter_noqa(
            findings,
            raw_text.splitlines(),
            yaml_mode=True,
            allow_noqa=False,
        )
    kept: list[Finding] = []
    for finding in findings:
        cmt = cmts.get(finding.line, "")
        if not _comment_suppresses_rule(cmt, finding.rule, allow_noqa=False):
            kept.append(finding)
    return kept


def _comment_suppresses_rule(
    comment: str,
    rule_id: str,
    extra_codes: Sequence[str] = (),
    *,
    allow_noqa: bool = True,
) -> bool:
    """Check whether a comment string suppresses ``rule_id`` via ``frenck-ignore`` or ``# noqa``."""
    if not comment:
        return False
    low = comment.lower()
    target = rule_id.upper()

    # 1. Dedicated `frenck-ignore` directive (`#`, `//`, `/* ... */`, or `{# ... #}`).
    #    Safe under Ruff 0.16.7 + RUF100 + `ruff --fix` (place BEFORE any Ruff noqa comment).
    if "frenck-ignore" in low:
        for m in _FRENCK_IGNORE_RE.finditer(comment):
            if m.group("colon") is None:
                return True
            m_codes = _FRENCK_CODE_LIST_RE.match(comment, m.end())
            if m_codes is None:
                continue
            codes = {c.strip().upper() for c in m_codes.group(1).split(",") if c.strip()}
            if "FRENCK" in codes or target in codes:
                return True
            if any(target.startswith(f"{code}-") for code in codes):
                return True

    # 2. Ruff noqa directive (bare form or explicit Ruff codes matching ``extra_codes``).
    if allow_noqa and "noqa" in low:
        for m in _NOQA_DIRECTIVE_RE.finditer(comment):
            if m.group("colon") is None:
                return True
            m_codes = _RUFF_CODE_LIST_RE.match(comment, m.end())
            if m_codes is None:
                continue
            codes = {c.upper() for c in re.split(r"[\s,]+", m_codes.group(1).strip()) if c}
            for extra in extra_codes:
                if extra.upper() in codes:
                    return True
    return False


def is_noqa_suppressed(
    lines: Sequence[str],
    lineno: int,
    rule_id: str,
    extra_codes: Sequence[str] = (),
    *,
    allow_js_comment: bool = False,
    allow_hash_comment: bool = True,
    yaml_mode: bool = False,
    allow_noqa: bool = True,
) -> bool:
    """Return True when line ``lineno`` (1-based) suppresses ``rule_id`` via ``frenck-ignore`` or ``# noqa``."""
    if lineno < 1 or lineno > len(lines):
        return False
    line = lines[lineno - 1]
    low = line.lower()
    if "frenck-ignore" not in low and (not allow_noqa or "noqa" not in low):
        return False
    comment = _extract_comment_tail(
        line,
        allow_js_comment=allow_js_comment,
        allow_hash_comment=allow_hash_comment,
        yaml_mode=yaml_mode,
    )
    return _comment_suppresses_rule(comment, rule_id, extra_codes, allow_noqa=allow_noqa)


def _filter_noqa(
    findings: list[Finding],
    lines: Sequence[str],
    extra_codes_by_idx: Mapping[int, Sequence[str]] | None = None,
    *,
    yaml_mode: bool = False,
    allow_noqa: bool = True,
    skip_indices: frozenset[int] = frozenset(),
) -> list[Finding]:
    """Drop findings suppressed by inline ``# frenck-ignore`` or ``# noqa`` directives."""
    kept: list[Finding] = []
    for idx, finding in enumerate(findings):
        if idx in skip_indices:
            kept.append(finding)
            continue
        extras = extra_codes_by_idx.get(idx, ()) if extra_codes_by_idx else ()
        if not is_noqa_suppressed(
            lines,
            finding.line,
            finding.rule,
            extras,
            yaml_mode=yaml_mode,
            allow_noqa=allow_noqa,
        ):
            kept.append(finding)
    return kept


def _dedupe_findings(findings: Sequence[Finding]) -> list[Finding]:
    """Deduplicate identical findings while preserving order."""
    return list(dict.fromkeys(findings))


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
    """Scalar string carrying its 1-based YAML span, character indices, and scalar style."""

    line: int
    end_line: int
    col: int
    end_col: int
    start_index: int
    end_index: int
    style: str | None

    def __new__(
        cls,
        value: str,
        line: int,
        end_line: int | None = None,
        col: int = 0,
        end_col: int = 0,
        start_index: int = 0,
        end_index: int = 0,
        style: str | None = None,
    ) -> _LineStr:
        obj = super().__new__(cls, value)
        obj.line = line
        obj.end_line = line if end_line is None else max(line, end_line)
        obj.col = col
        obj.end_col = end_col
        obj.start_index = start_index
        obj.end_index = end_index
        obj.style = style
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
        end_col=node.end_mark.column,
        start_index=node.start_mark.index,
        end_index=node.end_mark.index,
        style=node.style,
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
_GIT_CAT_FILE_Z_CACHE: dict[str, bool] = {}

_REMOTE_DEFAULT_BASE_CANDIDATES: Final[tuple[str, ...]] = (
    "refs/remotes/origin/master",
    "refs/remotes/origin/main",
)

_DEFAULT_BASE_CANDIDATES: Final[tuple[str, ...]] = (
    *_REMOTE_DEFAULT_BASE_CANDIDATES,
    "master",
    "main",
)

_SAFE_GIT_DIFF_CONFIG: Final[tuple[str, ...]] = (
    "-c",
    "core.quotepath=false",
    "-c",
    "diff.noprefix=false",
    "-c",
    "diff.mnemonicPrefix=false",
    "-c",
    "diff.relative=false",
    "-c",
    "diff.suppressBlankEmpty=false",
    "-c",
    "diff.interHunkContext=0",
    "-c",
    "diff.colorMoved=no",
    "-c",
    "color.diff=never",
    "-c",
    "color.ui=never",
)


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
        encoding="utf-8",
        errors="replace",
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
            encoding="utf-8",
            errors="replace",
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
    if binary:
        return subprocess.run(
            [exe, *args],
            cwd=str(repo_root),
            capture_output=True,
            text=False,
            check=False,
        )
    return subprocess.run(
        [exe, *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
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


def _git_merge_base(repo_root: Path, ref_a: str, ref_b: str, git_exe: str) -> str | None:
    res = _run_git(repo_root, ["merge-base", ref_a, ref_b], git_exe=git_exe)
    if res.returncode != 0:
        return None
    out = str(res.stdout).strip()
    return out or None


def _collect_remote_default_base_shas(repo_root: Path, git_exe: str) -> list[str]:
    """Return deduplicated commit SHAs for remote default base refs in priority order."""
    shas: list[str] = []
    for candidate in _REMOTE_DEFAULT_BASE_CANDIDATES:
        sha = _git_rev_parse(repo_root, candidate, git_exe)
        if sha and sha not in shas:
            shas.append(sha)
    return shas


def _collect_default_base_shas(repo_root: Path, git_exe: str) -> list[str]:
    """Return deduplicated commit SHAs for existing default base refs in priority order."""
    shas: list[str] = []
    for candidate in _DEFAULT_BASE_CANDIDATES:
        sha = _git_rev_parse(repo_root, candidate, git_exe)
        if sha and sha not in shas:
            shas.append(sha)
    return shas


def _compute_sync_exclusions(
    repo_root: Path, base_sha: str, head_sha: str, git_exe: str
) -> tuple[tuple[str, ...], str | None]:
    """Detect default-branch commits pulled in via a sync merge between ``base_sha`` and ``head_sha``."""
    extra_not: list[str] = []
    sync_diff_base: str | None = None
    for cand_sha in _collect_default_base_shas(repo_root, git_exe):
        if _git_is_ancestor(repo_root, head_sha, cand_sha, git_exe):
            continue
        if _git_is_ancestor(repo_root, cand_sha, base_sha, git_exe):
            continue
        mb = _git_merge_base(repo_root, cand_sha, head_sha, git_exe)
        if mb is not None and not _git_is_ancestor(repo_root, mb, base_sha, git_exe):
            extra_not.append(cand_sha)
            if sync_diff_base is None:
                sync_diff_base = mb
    return tuple(extra_not), sync_diff_base


def _resolve_auto_refs(
    repo_root: Path, git_exe: str | None = None
) -> tuple[str, str, tuple[str, ...], str | None] | None:
    """Resolve ``(base_sha, head_sha, extra_not_shas, sync_diff_base)`` for ``auto`` ranges.

    Resolution priority:
      1. ``PRE_COMMIT_FROM_REF`` / ``PRE_COMMIT_TO_REF``
      2. ``@{upstream}..HEAD``
      3. ``merge-base(origin/master|origin/main|master|main, HEAD)..HEAD``
      4. ``<head_sha>~1..<head_sha>``
    Returns ``None`` when the range is empty (``base == head``) or cannot be resolved.
    """
    exe = git_exe or resolve_git_executable(repo_root)

    from_ref = os.environ.get("PRE_COMMIT_FROM_REF", "").strip()
    to_ref = os.environ.get("PRE_COMMIT_TO_REF", "").strip()
    if to_ref == ZERO_OID:
        # Branch deletion push (`git push --delete`): nothing to audit
        return None

    remote_default_shas = _collect_remote_default_base_shas(repo_root, exe)

    head_sha = _git_rev_parse(repo_root, to_ref, exe) if to_ref else None
    if from_ref and to_ref and from_ref != ZERO_OID:
        base_sha = _git_rev_parse(repo_root, from_ref, exe)
        if base_sha and head_sha:
            if base_sha == head_sha:
                return None
            if _git_is_ancestor(repo_root, base_sha, head_sha, exe):
                if any(
                    _git_is_ancestor(repo_root, head_sha, remote_sha, exe)
                    for remote_sha in remote_default_shas
                ):
                    # Fast-forward sync onto already-published origin/master|origin/main: nothing new
                    return None
                extra_not, sync_diff_base = _compute_sync_exclusions(
                    repo_root, base_sha, head_sha, exe
                )
                return (base_sha, head_sha, extra_not, sync_diff_base)
            # Diverged force-push: fall through to merge-base against default branch

    if head_sha is None:
        head_sha = _git_rev_parse(repo_root, "HEAD", exe)
        if head_sha is None:
            return None

    had_upstream = False
    if not from_ref:
        upstream_sha = _git_rev_parse(repo_root, "@{upstream}", exe)
        if upstream_sha:
            had_upstream = True
            if upstream_sha == head_sha:
                return None
            if _git_is_ancestor(repo_root, upstream_sha, head_sha, exe):
                if any(
                    _git_is_ancestor(repo_root, head_sha, remote_sha, exe)
                    for remote_sha in remote_default_shas
                ):
                    return None
                extra_not, sync_diff_base = _compute_sync_exclusions(
                    repo_root, upstream_sha, head_sha, exe
                )
                return (upstream_sha, head_sha, extra_not, sync_diff_base)
            # Diverged local rebase vs @{upstream}: fall through to merge-base against default branch

    for cand_sha in _collect_default_base_shas(repo_root, exe):
        mb_sha = _git_merge_base(repo_root, cand_sha, head_sha, exe)
        if mb_sha and mb_sha != head_sha:
            return (mb_sha, head_sha, (), None)
        if mb_sha == head_sha:
            if from_ref or (had_upstream and cand_sha in remote_default_shas):
                # New branch push, force-push reset, or diverged local branch reset onto an
                # existing default-branch commit -> nothing new to audit.
                return None
            # On the base branch itself: fall back to <head_sha>~1 if present
            break

    parent_sha = _git_rev_parse(repo_root, f"{head_sha}~1", exe)
    if parent_sha and parent_sha != head_sha:
        return (parent_sha, head_sha, (), None)
    return None


def _resolve_auto_base_head(
    repo_root: Path, git_exe: str | None = None
) -> tuple[str, str] | None:
    """Backward-compatible ``(base_sha, head_sha)`` wrapper around ``_resolve_auto_refs``."""
    resolved = _resolve_auto_refs(repo_root, git_exe=git_exe)
    if resolved is None:
        return None
    return (resolved[0], resolved[1])


def resolve_auto_commit_range(
    repo_root: Path, git_exe: str | None = None
) -> str | None:
    """Resolve ``--commits auto`` to ``BASE..HEAD`` (with optional ``^<base>`` exclusions) or ``None``."""
    resolved = _resolve_auto_refs(repo_root, git_exe=git_exe)
    if resolved is None:
        return None
    base_sha, head_sha, extra_not, _ = resolved
    if extra_not:
        return " ".join([f"{base_sha}..{head_sha}", *(f"^{sha}" for sha in extra_not)])
    return f"{base_sha}..{head_sha}"


def resolve_auto_diff_range(
    repo_root: Path, git_exe: str | None = None
) -> str | None:
    """Resolve ``--diff auto`` to ``BASE...HEAD`` (using sync merge-base when applicable) or ``None``."""
    resolved = _resolve_auto_refs(repo_root, git_exe=git_exe)
    if resolved is None:
        return None
    base_sha, head_sha, _, sync_diff_base = resolved
    diff_base = sync_diff_base or base_sha
    if diff_base == head_sha:
        return None
    return f"{diff_base}...{head_sha}"


def _range_is_empty(repo_root: Path, rev_range: str, git_exe: str) -> bool:
    """Return True when ``BASE..HEAD`` or ``BASE...HEAD`` resolves to identical commits."""
    primary = rev_range.split()[0] if rev_range.strip() else ""
    sep = "..." if "..." in primary else (".." if ".." in primary else "")
    if not sep:
        return False
    left, right = primary.split(sep, 1)
    if not left or not right:
        return False
    left_sha = _git_rev_parse(repo_root, left, git_exe)
    right_sha = _git_rev_parse(repo_root, right, git_exe)
    return left_sha is not None and right_sha is not None and left_sha == right_sha


def _extract_range_base(repo_root: Path, rev_range: str, git_exe: str) -> str | None:
    primary = rev_range.split()[0] if rev_range.strip() else ""
    sep = "..." if "..." in primary else (".." if ".." in primary else "")
    if not sep:
        return None
    left = primary.split(sep, 1)[0]
    if not left:
        return None
    return _git_rev_parse(repo_root, left, git_exe)


def _git_supports_cat_file_batch_z(repo_root: Path, git_exe: str) -> bool:
    """Return True when ``git cat-file --batch -Z`` (Git >= 2.38) is supported."""
    cached = _GIT_CAT_FILE_Z_CACHE.get(git_exe)
    if cached is not None:
        return cached
    probe = subprocess.run(
        [git_exe, "cat-file", "--batch", "-Z"],
        cwd=str(repo_root),
        input=b"",
        capture_output=True,
        check=False,
    )
    supported = probe.returncode == 0
    if supported or b"not a git repository" not in probe.stderr.lower():
        _GIT_CAT_FILE_Z_CACHE[git_exe] = supported
    return supported


class _GitBatchCatFile:
    """Single persistent ``git cat-file --batch`` pipe for fast blob reads."""

    def __init__(self, repo_root: Path, git_exe: str) -> None:
        self._repo_root = repo_root
        self._git_exe = git_exe
        self._proc: subprocess.Popen[bytes] | None = None
        self._nul_mode: bool = False
        self._cache: dict[str, bytes | None] = {}

    @property
    def repo_root(self) -> Path:
        return self._repo_root

    @property
    def git_exe(self) -> str:
        return self._git_exe

    def __enter__(self) -> _GitBatchCatFile:
        self._nul_mode = _git_supports_cat_file_batch_z(self._repo_root, self._git_exe)
        cmd = (
            [self._git_exe, "cat-file", "--batch", "-Z"]
            if self._nul_mode
            else [self._git_exe, "cat-file", "--batch"]
        )
        self._proc = subprocess.Popen(
            cmd,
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

    @staticmethod
    def _read_until_nul(stream: Any) -> bytes:
        buf = bytearray()
        while True:
            ch = stream.read(1)
            if not ch or ch == b"\x00":
                break
            buf.extend(ch)
        return bytes(buf)

    def read_blob(self, spec: str) -> bytes | None:
        """Read a git object (OID or ``<commit>:<path>``) via the persistent pipe."""
        if not spec or spec == ZERO_OID:
            return None
        if "\x00" in spec or (not self._nul_mode and ("\n" in spec or "\r" in spec)):
            return None
        if spec in self._cache:
            return self._cache[spec]
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            return None
        if self._nul_mode:
            self._proc.stdin.write(spec.encode("utf-8") + b"\x00")
            self._proc.stdin.flush()
            header = self._read_until_nul(self._proc.stdout)
        else:
            self._proc.stdin.write(f"{spec}\n".encode())
            self._proc.stdin.flush()
            header = self._proc.stdout.readline()
        if not header:
            self._cache[spec] = None
            return None
        parts = header.decode("utf-8", errors="replace").strip().split()
        if len(parts) != 3 or parts[1] not in {"blob", "tree", "commit", "tag"}:
            self._cache[spec] = None
            return None
        try:
            size = int(parts[2])
        except ValueError:
            self._cache[spec] = None
            return None
        data = self._proc.stdout.read(size)
        # Consume trailing record delimiter (NUL under -Z, LF otherwise) to keep pipe synchronized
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
    rev_args = commit_range.split() if " " in commit_range else [commit_range]
    sentinel_token = f"__FRENCK_CMT_{secrets.token_hex(12)}__"
    sentinel_bytes = f"\x1e{sentinel_token}\x1e".encode()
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
            f"--format=%x1e{sentinel_token}%x1e%H%x00%P%x00%B%x00",
            *rev_args,
        ],
        git_exe=git_exe,
        binary=True,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git log failed for range '{commit_range}': {err}")

    raw: bytes = proc.stdout
    commits: list[CommitRecord] = []
    for chunk in raw.split(sentinel_bytes):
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
) -> tuple[list[tuple[str, str, str, tuple[str, ...]]], dict[str, list[tuple[int, str]]]]:
    """Inspect a merge commit via ``git diff-tree --cc`` for evil-merge edits.

    Returns ``(touched_entries, added_lines_by_path)`` where each entry in
    ``touched_entries`` is ``(path, new_mode, new_oid, parent_oids)`` and each item in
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

    touched: list[tuple[str, str, str, tuple[str, ...]]] = []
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
            parent_oids = tuple(parts[num_parents + 1 : 2 * num_parents + 1])
            new_oid = parts[2 * num_parents + 1]
            touched.append((path, new_mode, new_oid, parent_oids))
        i += 2

    if not touched:
        return [], {}

    patch_proc = _run_git(
        repo_root,
        [
            *_SAFE_GIT_DIFF_CONFIG,
            "diff-tree",
            "--cc",
            "-p",
            "--unified=0",
            "--no-ext-diff",
            "--no-color",
            "--no-textconv",
            "-r",
            "--no-commit-id",
            sha,
        ],
        git_exe=git_exe,
        binary=True,
    )
    if patch_proc.returncode != 0 or not patch_proc.stdout:
        return touched, {}

    text = patch_proc.stdout.decode("utf-8", errors="replace")
    return touched, _parse_combined_diff_added_lines(text, num_parents)


_UNIFIED_HUNK_RE: Final = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_COMBINED_HUNK_RE: Final = re.compile(
    r"^(@{3,})\s+((?:-\d+(?:,\d+)?\s+)+)\+(\d+)(?:,(\d+))?\s+\1"
)
_COMBINED_PARENT_SPAN_RE: Final = re.compile(r"-\d+(?:,(\d+))?")

_GIT_C_ESCAPES: Final[dict[str, int]] = {
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    '"': ord('"'),
    "\\": ord("\\"),
}


def _unquote_git_c_path(quoted: str) -> str:
    """Decode git's C-style quoted path interior (without surrounding quotes)."""
    out = bytearray()
    i = 0
    n = len(quoted)
    while i < n:
        ch = quoted[i]
        if ch == "\\" and i + 1 < n:
            nxt = quoted[i + 1]
            if nxt in _GIT_C_ESCAPES:
                out.append(_GIT_C_ESCAPES[nxt])
                i += 2
                continue
            if i + 3 < n and all(c in "01234567" for c in quoted[i + 1 : i + 4]):
                out.append(int(quoted[i + 1 : i + 4], 8) & 0xFF)
                i += 4
                continue
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def _parse_diff_plus_header(line: str) -> str | None:
    """Extract target path from a ``+++ `` diff header (handles C-quoted paths and trailing tabs)."""
    rest = line[4:].removesuffix("\t")
    if rest == "/dev/null":
        return None
    if len(rest) >= 2 and rest.startswith('"') and rest.endswith('"'):
        rest = _unquote_git_c_path(rest[1:-1])
    if rest.startswith("b/"):
        return rest[2:]
    return None


def _split_diff_lines(text: str) -> list[str]:
    """Split git diff text strictly on LF so embedded Unicode/control newlines cannot desync hunk counts."""
    raw_lines = text.split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines.pop()
    return [ln[:-1] if ln.endswith("\r") else ln for ln in raw_lines]


def _parse_unified_diff_added_lines(
    text: str,
) -> dict[str, list[tuple[int, str]]]:
    """Parse unified diff text with strict hunk line counting (immune to ``+++ b/`` in hunk bodies)."""
    added: dict[str, list[tuple[int, str]]] = defaultdict(list)
    current_path: str | None = None
    rem_old = 0
    rem_new = 0
    cur_new_line = 0

    for line in _split_diff_lines(text):
        if rem_old > 0 or rem_new > 0:
            if line.startswith("\\"):
                continue
            if line.startswith("+"):
                if current_path is not None:
                    added[current_path].append((cur_new_line, line[1:]))
                cur_new_line += 1
                rem_new = max(0, rem_new - 1)
            elif line.startswith("-"):
                rem_old = max(0, rem_old - 1)
            else:
                cur_new_line += 1
                rem_old = max(0, rem_old - 1)
                rem_new = max(0, rem_new - 1)
            continue

        if line.startswith("diff --git "):
            current_path = None
            continue
        if line.startswith("+++ "):
            current_path = _parse_diff_plus_header(line)
            if current_path is not None:
                added.setdefault(current_path, [])
            continue
        if current_path is None:
            continue
        m = _UNIFIED_HUNK_RE.match(line)
        if m is not None:
            rem_old = int(m.group(2)) if m.group(2) is not None else 1
            cur_new_line = int(m.group(3))
            rem_new = int(m.group(4)) if m.group(4) is not None else 1

    return dict(added)


def _parse_combined_diff_added_lines(
    text: str, num_parents: int
) -> dict[str, list[tuple[int, str]]]:
    """Parse ``git diff-tree --cc -p`` with exact parent/result hunk line counting."""
    added_by_path: dict[str, list[tuple[int, str]]] = defaultdict(list)
    current_path: str | None = None
    cur_line = 0
    rem_parents: list[int] = []
    rem_res = 0

    for line in _split_diff_lines(text):
        if rem_res > 0 or any(r > 0 for r in rem_parents):
            if line.startswith("\\"):
                continue
            if len(line) < num_parents:
                continue
            prefix = line[:num_parents]
            content = line[num_parents:]
            if "-" in prefix:
                for j, ch in enumerate(prefix):
                    if ch == "-" and j < len(rem_parents) and rem_parents[j] > 0:
                        rem_parents[j] -= 1
                continue
            for j, ch in enumerate(prefix):
                if ch == " " and j < len(rem_parents) and rem_parents[j] > 0:
                    rem_parents[j] -= 1
            if "+" in prefix and all(ch == "+" for ch in prefix):
                if current_path is not None:
                    added_by_path[current_path].append((cur_line, content))
            cur_line += 1
            if rem_res > 0:
                rem_res -= 1
            continue

        if line.startswith(("diff --cc ", "diff --combined ")):
            current_path = None
            continue
        if line.startswith("+++ "):
            current_path = _parse_diff_plus_header(line)
            if current_path is not None:
                added_by_path.setdefault(current_path, [])
            continue
        if current_path is None:
            continue
        m_hunk = _COMBINED_HUNK_RE.match(line)
        if m_hunk is not None:
            parent_counts = [
                int(c) if c else 1
                for c in _COMBINED_PARENT_SPAN_RE.findall(m_hunk.group(2))
            ]
            if len(parent_counts) == num_parents:
                rem_parents = parent_counts
                cur_line = int(m_hunk.group(3))
                rem_res = int(m_hunk.group(4)) if m_hunk.group(4) is not None else 1

    return dict(added_by_path)


def _extract_commit_added_lines_via_diff_tree(
    repo_root: Path, commit_sha: str, git_exe: str
) -> dict[str, list[tuple[int, str]]]:
    """Extract added lines for all non-binary modified files in a commit via a single ``git diff-tree``."""
    proc = _run_git(
        repo_root,
        [
            *_SAFE_GIT_DIFF_CONFIG,
            "-c",
            "diff.algorithm=histogram",
            "diff-tree",
            "-r",
            "-p",
            "--unified=0",
            "--no-ext-diff",
            "--no-color",
            "--no-textconv",
            "--no-renames",
            "--no-commit-id",
            "--root",
            commit_sha,
        ],
        git_exe=git_exe,
        binary=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        return {}
    return _parse_unified_diff_added_lines(proc.stdout.decode("utf-8", errors="replace"))


def _extract_blob_pair_added_lines_via_git(
    repo_root: Path, old_oid: str, new_oid: str, git_exe: str
) -> list[tuple[int, str]]:
    """Fallback per-blob ``git diff --text`` for files suppressed by ``.gitattributes -diff``."""
    proc = _run_git(
        repo_root,
        [
            *_SAFE_GIT_DIFF_CONFIG,
            "-c",
            "diff.algorithm=histogram",
            "diff",
            "--no-ext-diff",
            "--no-color",
            "--no-textconv",
            "--unified=0",
            "--text",
            old_oid,
            new_oid,
        ],
        git_exe=git_exe,
        binary=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        return []
    parsed = _parse_unified_diff_added_lines(proc.stdout.decode("utf-8", errors="replace"))
    out: list[tuple[int, str]] = []
    for lines in parsed.values():
        out.extend(lines)
    return out


def _compute_line_multiset_added(old_text: str | None, new_text: str) -> list[tuple[int, str]]:
    """O(N) added-line multiset difference for decompressed ``.jsonl.gz`` traces."""
    new_lines = new_text.splitlines()
    if old_text is None:
        return [(idx + 1, line) for idx, line in enumerate(new_lines)]
    old_lines = old_text.splitlines()
    if old_lines == new_lines:
        return []
    old_counts = Counter(old_lines)
    added: list[tuple[int, str]] = []
    for idx, line in enumerate(new_lines, start=1):
        if old_counts[line] > 0:
            old_counts[line] -= 1
        else:
            added.append((idx, line))
    return added


def _decode_commit_blob(
    rel_path: str, raw_bytes: bytes
) -> tuple[str | None, list[str]]:
    """Decode a git blob, with bounded gzip decompression for ``.jsonl.gz`` bus traces."""
    if rel_path.endswith(".jsonl.gz"):
        max_bytes = int(getattr(_PRIVACY_MOD, "_MAX_DECOMPRESSED_CHECK_BYTES", 64 * 1024 * 1024))
        allow_marker = (
            getattr(_PRIVACY_MOD, "ALLOW_SAMPLES", "privacy-check: allow-samples")
            if _PRIVACY_MOD is not None
            else "privacy-check: allow-samples"
        )
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as gz_fh:
                payload = gz_fh.read(max_bytes + 1)
        except (OSError, EOFError, zlib.error):
            return "", ["corrupt bus trace"]
        if len(payload) > max_bytes:
            prefix = payload[:max_bytes].decode("utf-8", errors="replace")
            extra = [] if allow_marker in prefix else ["oversized bus trace"]
            return prefix, extra
        return payload.decode("utf-8", errors="replace"), []

    if _is_binary_bytes(raw_bytes):
        return None, []
    return raw_bytes.decode("utf-8", errors="replace"), []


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
            *_SAFE_GIT_DIFF_CONFIG,
            "diff",
            "--no-ext-diff",
            "--unified=0",
            "--no-color",
            "--no-textconv",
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
    parsed = _parse_unified_diff_added_lines(text)
    result: dict[str, set[int]] = {
        path: {ln for ln, _ in lines} for path, lines in parsed.items() if lines
    }

    # Fallback for text files suppressed from patch output by `.gitattributes -diff`
    if "Binary files " in text:
        raw_proc = _run_git(
            repo_root,
            [
                "-c",
                "core.quotepath=false",
                "diff",
                "--raw",
                "-z",
                "--no-renames",
                "--no-abbrev",
                diff_range,
            ],
            git_exe=exe,
            binary=True,
        )
        if raw_proc.returncode == 0 and raw_proc.stdout:
            candidates: list[tuple[str, str, str, str, str]] = []
            tokens = raw_proc.stdout.lstrip(b"\x00\r\n").split(b"\x00")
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
                    old_mode, new_mode, old_oid, new_oid, status = parts[:5]
                    if (
                        path not in parsed
                        and status != "D"
                        and new_oid != ZERO_OID
                        and new_mode != "160000"
                    ):
                        candidates.append((old_mode, new_mode, old_oid, new_oid, path))
                i += 2

            if candidates:
                with _GitBatchCatFile(repo_root, exe) as cat_file:
                    for old_mode, _new_mode, old_oid, new_oid, path in candidates:
                        new_bytes = cat_file.read_blob(new_oid)
                        if new_bytes is None or _is_binary_bytes(new_bytes):
                            continue
                        is_new_or_bin_old = old_oid == ZERO_OID or old_mode == "160000"
                        if not is_new_or_bin_old:
                            old_bytes = cat_file.read_blob(old_oid)
                            if old_bytes is None or _is_binary_bytes(old_bytes):
                                is_new_or_bin_old = True
                        if is_new_or_bin_old:
                            line_count = len(new_bytes.decode("utf-8", errors="replace").splitlines())
                            if line_count > 0:
                                result[path] = set(range(1, line_count + 1))
                        elif old_oid != new_oid:
                            fb_lines = _extract_blob_pair_added_lines_via_git(
                                repo_root, old_oid, new_oid, exe
                            )
                            if fb_lines:
                                result[path] = {ln for ln, _ in fb_lines}

    return result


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
    *,
    extra_privacy_hits: Sequence[str] = (),
) -> list[Finding]:
    """Run FRENCK-CMT-01 conflict-marker and FRENCK-CMT-03 secret/PII checks."""
    out: list[Finding] = []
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
        suffix = Path(rel_path).suffix.lower()
        is_js_like = suffix in {
            ".js",
            ".mjs",
            ".cjs",
            ".ts",
            ".mts",
            ".cts",
            ".jsx",
            ".tsx",
            ".css",
            ".scss",
        }
        is_yaml_like = suffix in {".yaml", ".yml"}
        is_json_like = suffix in {".json", ".jsonl"}
        yaml_comments: dict[int, str] | None = None
        if is_yaml_like and full_blob_text and "frenck-ignore" in full_blob_text.lower():
            yaml_comments = _extract_yaml_comments_by_line(full_blob_text)
        for lineno, line in added_lines:
            if is_yaml_like and yaml_comments is not None:
                if _comment_suppresses_rule(
                    yaml_comments.get(lineno, ""), "FRENCK-CMT-03", allow_noqa=False
                ):
                    continue
            elif is_noqa_suppressed(
                [line],
                1,
                "FRENCK-CMT-03",
                allow_js_comment=is_js_like,
                allow_hash_comment=not is_js_like and not is_json_like,
                yaml_mode=is_yaml_like,
                allow_noqa=not is_yaml_like and not is_json_like,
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
        is_translation_file = (
            "translations" in path_obj.parts or rel_path == f"{COMPONENT_REL}/strings.json"
        )
        if not is_translation_file:
            data_suffixes: tuple[str, ...] = getattr(
                _PRIVACY_MOD, "DATA_SUFFIXES", (".json", ".yaml", ".yml", ".jsonl")
            )
            is_data_file = path_obj.suffix in data_suffixes or path_obj.name.endswith(".jsonl.gz")

            # Emit blob-level trace anomalies (e.g. corrupt / oversized .jsonl.gz) once per file
            first_line = added_lines[0][0] if added_lines else 1
            for hit in extra_privacy_hits:
                out.append(
                    Finding(
                        rule="FRENCK-CMT-03",
                        path=rel_path,
                        line=first_line,
                        message=f"Potential personal data / secret ({hit}) in commit history",
                        commit=commit_sha,
                    )
                )

            # Emit filename-only findings (e.g. TRACE_FILENAME_MAC) ONCE per file
            filename_hits = _PRIVACY_MOD.findings(
                "", data_file=is_data_file, filename=path_obj.name
            )
            for hit in filename_hits:
                out.append(
                    Finding(
                        rule="FRENCK-CMT-03",
                        path=rel_path,
                        line=first_line,
                        message=f"Potential personal data / secret ({hit} in filename) in commit history",
                        commit=commit_sha,
                    )
                )

            if added_lines:
                is_oracle = (
                    path_obj.name == "firmware_oracle.json"
                    and '"generator": "own-firmware-oracle"' in full_blob_text
                )
                qemu_frames = (
                    getattr(_PRIVACY_MOD, "_ORACLE_QEMU_WHO13_FRAMES", ()) if is_oracle else ()
                )
                added_joined = "\n".join(line for _, line in added_lines)
                for qemu_frame in qemu_frames:
                    added_joined = added_joined.replace(qemu_frame, "")
                # Pass filename="" here so content findings are separated cleanly from filename hits
                content_hits = _PRIVACY_MOD.findings(
                    added_joined, data_file=is_data_file, filename=""
                )
                if content_hits:
                    reported_kinds: set[str] = set()
                    for lineno, line in added_lines:
                        line_text = line
                        for qemu_frame in qemu_frames:
                            line_text = line_text.replace(qemu_frame, "")
                        line_hits = _PRIVACY_MOD.findings(
                            line_text, data_file=is_data_file, filename=""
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
                    # Catch any multi-line content hits not matched on a single line
                    for hit in content_hits:
                        if hit not in reported_kinds:
                            out.append(
                                Finding(
                                    rule="FRENCK-CMT-03",
                                    path=rel_path,
                                    line=first_line,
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
    default_base_shas = _collect_default_base_shas(repo_root, exe)
    commits = _stream_commits(repo_root, commit_range, exe)
    if not commits:
        return []

    findings: list[Finding] = []
    py_index_cache: dict[str, RepoCodeIndex] = {}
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

            # FRENCK-CMT-02: Stray non-sync merge commits (must be strictly 2-parent sync of base)
            if is_merge and not allow_merge_commits:
                is_base_sync = False
                if len(commit.parents) == 2:
                    second_parent = commit.parents[1]
                    candidate_bases: list[str] = []
                    if range_base is not None and not _git_is_ancestor(
                        repo_root, commit.sha, range_base, exe
                    ):
                        candidate_bases.append(range_base)
                    for cand_sha in default_base_shas:
                        if cand_sha not in candidate_bases and not _git_is_ancestor(
                            repo_root, commit.sha, cand_sha, exe
                        ):
                            candidate_bases.append(cand_sha)
                    is_base_sync = any(
                        _git_is_ancestor(repo_root, second_parent, base_cand, exe)
                        for base_cand in candidate_bases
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
            touched_js_dirs: set[str] = set()

            if not is_merge:
                # Lazily run ONE hardened `git diff-tree -r -p -U0` per commit if any non-.jsonl.gz file is modified
                diff_tree_added: dict[str, list[tuple[int, str]]] | None = None
                for ch in commit.changes:
                    touched_paths_all.append(ch.path)
                    if (
                        per_commit_ast
                        and ch.path.startswith(f"{FRONTEND_REL}/")
                        and ch.path.endswith(".js")
                        and (ch.new_mode.startswith("100") or ch.old_mode.startswith("100"))
                        and not _is_in_skip_dir(ch.path)
                    ):
                        js_dir = PurePosixPath(ch.path).parent.as_posix()
                        touched_js_dirs.add("" if js_dir == "." else js_dir)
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
                    if new_bytes is None:
                        continue
                    new_text, extra_privacy_hits = _decode_commit_blob(ch.path, new_bytes)
                    if new_text is None:
                        continue
                    is_gz_trace = ch.path.endswith(".jsonl.gz")
                    is_new_file = (
                        ch.status == "A" or ch.old_oid == ZERO_OID or ch.old_mode == "160000"
                    )
                    if is_new_file:
                        added_lines = [
                            (idx + 1, line) for idx, line in enumerate(new_text.splitlines())
                        ]
                    elif ch.old_oid == ch.new_oid:
                        added_lines = []
                    elif is_gz_trace:
                        old_bytes = cat_file.read_blob(ch.old_oid)
                        old_text: str | None = None
                        if old_bytes is not None:
                            old_text, _ = _decode_commit_blob(ch.path, old_bytes)
                        added_lines = _compute_line_multiset_added(old_text, new_text)
                    else:
                        if diff_tree_added is None:
                            diff_tree_added = _extract_commit_added_lines_via_diff_tree(
                                repo_root, commit.sha, exe
                            )
                        if ch.path in diff_tree_added:
                            added_lines = diff_tree_added[ch.path]
                        else:
                            # Fallback when `.gitattributes -diff` suppresses a non-binary file from diff-tree
                            added_lines = _extract_blob_pair_added_lines_via_git(
                                repo_root, ch.old_oid, ch.new_oid, exe
                            )
                    findings.extend(
                        _check_commit_added_lines_privacy_and_secrets(
                            ch.path,
                            added_lines,
                            new_text,
                            commit.sha,
                            extra_privacy_hits=extra_privacy_hits,
                        )
                    )
                    if per_commit_ast and not is_gz_trace and ch.new_mode.startswith("100"):
                        tier_c_blobs.append((ch.path, new_bytes))
            else:
                # Merge commit: inspect evil-merge conflict edits via git diff-tree --cc
                evil_touched, evil_added = _inspect_merge_evil_diff(
                    repo_root, commit.sha, len(commit.parents), exe
                )
                for path, new_mode, new_oid, parent_oids in evil_touched:
                    touched_paths_all.append(path)
                    if (
                        per_commit_ast
                        and path.startswith(f"{FRONTEND_REL}/")
                        and path.endswith(".js")
                        and (
                            new_mode.startswith("100")
                            or new_oid == ZERO_OID
                            or any(p != ZERO_OID for p in parent_oids)
                        )
                        and not _is_in_skip_dir(path)
                    ):
                        js_dir = PurePosixPath(path).parent.as_posix()
                        touched_js_dirs.add("" if js_dir == "." else js_dir)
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
                    if new_bytes is None:
                        continue
                    new_text, extra_privacy_hits = _decode_commit_blob(path, new_bytes)
                    if new_text is None:
                        continue
                    is_gz_trace = path.endswith(".jsonl.gz")
                    if is_gz_trace or path not in evil_added:
                        # Combine parent lines so only lines absent from all parents are audited
                        # (covers `.jsonl.gz` traces as well as `.gitattributes -diff` / binary->text evil merges)
                        parent_lines: list[str] = []
                        for p_oid in parent_oids:
                            if not p_oid or p_oid == ZERO_OID:
                                continue
                            p_bytes = cat_file.read_blob(p_oid)
                            if p_bytes is not None:
                                p_text, _ = _decode_commit_blob(path, p_bytes)
                                if p_text:
                                    parent_lines.extend(p_text.splitlines())
                        parent_text = "\n".join(parent_lines) if parent_lines else None
                        added_lines = _compute_line_multiset_added(parent_text, new_text)
                    else:
                        added_lines = evil_added[path]
                    findings.extend(
                        _check_commit_added_lines_privacy_and_secrets(
                            path,
                            added_lines,
                            new_text,
                            commit.sha,
                            extra_privacy_hits=extra_privacy_hits,
                        )
                    )
                    if per_commit_ast and not is_gz_trace and new_mode.startswith("100"):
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
            if per_commit_ast and (tier_c_blobs or touched_js_dirs):
                findings.extend(
                    _audit_commit_snapshot_blobs(
                        commit.sha,
                        tier_c_blobs,
                        cat_file,
                        repo_root=repo_root,
                        git_exe=exe,
                        touched_js_dirs=touched_js_dirs,
                        parent_shas=commit.parents,
                        py_index_cache=py_index_cache,
                    )
                )

    return _dedupe_findings(findings)


def _is_in_skip_dir(rel_path: str) -> bool:
    """Return True if any parent directory component of ``rel_path`` is in ``_SKIP_DIRS``."""
    return any(part in _SKIP_DIRS for part in PurePosixPath(rel_path).parent.parts)


def _list_commit_dir_js_blobs(
    repo_root: Path,
    commit_sha: str,
    dir_rel: str,
    git_exe: str,
) -> dict[str, str]:
    """Return ``{filename: blob_oid}`` for regular ``.js`` blobs in ``commit_sha:dir_rel``."""
    if not commit_sha or not commit_sha.strip():
        return {}
    tree_spec = f"{commit_sha}:{dir_rel}" if dir_rel else f"{commit_sha}:"
    proc = _run_git(
        repo_root,
        ["-c", "core.quotepath=false", "ls-tree", "-z", tree_spec],
        git_exe=git_exe,
        binary=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        return {}
    out: dict[str, str] = {}
    for entry in proc.stdout.split(b"\x00"):
        if not entry:
            continue
        meta, sep, name_bytes = entry.partition(b"\t")
        if not sep or not name_bytes:
            continue
        parts = meta.decode("ascii", errors="replace").split()
        if len(parts) != 3:
            continue
        mode, obj_type, oid = parts
        if obj_type != "blob" or not mode.startswith("100"):
            continue
        name = name_bytes.decode("utf-8", errors="replace")
        if name.endswith(".js"):
            out[name] = oid
    return out


def _list_commit_component_py_blobs(
    repo_root: Path,
    commit_sha: str,
    git_exe: str,
) -> dict[str, str]:
    """Return ``{rel_path: blob_oid}`` for regular ``.py`` blobs under ``commit_sha:COMPONENT_REL``."""
    if not commit_sha or not commit_sha.strip():
        return {}
    proc = _run_git(
        repo_root,
        ["-c", "core.quotepath=false", "ls-tree", "-r", "-z", f"{commit_sha}:{COMPONENT_REL}"],
        git_exe=git_exe,
        binary=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        return {}
    out: dict[str, str] = {}
    for entry in proc.stdout.split(b"\x00"):
        if not entry:
            continue
        meta, sep, name_bytes = entry.partition(b"\t")
        if not sep or not name_bytes:
            continue
        parts = meta.decode("ascii", errors="replace").split()
        if len(parts) != 3:
            continue
        mode, obj_type, oid = parts
        if obj_type != "blob" or not mode.startswith("100"):
            continue
        sub_rel = name_bytes.decode("utf-8", errors="replace")
        if not sub_rel.endswith(".py"):
            continue
        full_rel = f"{COMPONENT_REL}/{sub_rel}"
        if not _is_in_skip_dir(full_rel):
            out[full_rel] = oid
    return out


def _audit_commit_snapshot_blobs(
    commit_sha: str,
    blobs: Sequence[tuple[str, bytes]],
    cat_file: _GitBatchCatFile,
    *,
    repo_root: Path | None = None,
    git_exe: str | None = None,
    touched_js_dirs: set[str] | None = None,
    parent_shas: Sequence[str] | None = None,
    py_index_cache: dict[str, RepoCodeIndex] | None = None,
) -> list[Finding]:
    """Tier C snapshot audit for every blob touched by ``commit_sha``."""
    out: list[Finding] = []
    eff_repo_root = repo_root if repo_root is not None else cat_file.repo_root
    eff_git_exe = (
        git_exe
        if git_exe is not None
        else (
            cat_file.git_exe
            if repo_root is None or repo_root == cat_file.repo_root
            else resolve_git_executable(eff_repo_root)
        )
    )
    js_siblings_by_dir: dict[str, dict[str, str]] = {}
    commit_code_index_holder: list[RepoCodeIndex] = []

    def _get_commit_code_index() -> RepoCodeIndex:
        if commit_code_index_holder:
            return commit_code_index_holder[0]
        idx = RepoCodeIndex()
        touched_py_blobs: dict[str, bytes] = {
            b_path: b_bytes
            for b_path, b_bytes in blobs
            if b_path.startswith(f"{COMPONENT_REL}/")
            and b_path.endswith(".py")
            and not _is_in_skip_dir(b_path)
        }
        commit_py_oids = _list_commit_component_py_blobs(
            eff_repo_root, commit_sha, eff_git_exe
        )
        for py_rel in sorted(set(commit_py_oids) | set(touched_py_blobs)):
            if py_rel in touched_py_blobs:
                raw_bytes = touched_py_blobs[py_rel]
                if _is_binary_bytes(raw_bytes):
                    continue
                try:
                    py_tree = ast.parse(
                        raw_bytes.decode("utf-8", errors="replace"), filename=py_rel
                    )
                except SyntaxError:
                    continue
                _index_module_into(py_tree, idx)
                continue
            oid = commit_py_oids[py_rel]
            cached_entry = py_index_cache.get(oid) if py_index_cache is not None else None
            if cached_entry is not None:
                _merge_code_index(idx, cached_entry)
                continue
            raw_bytes = cat_file.read_blob(oid)
            entry_idx = RepoCodeIndex()
            if raw_bytes is not None and not _is_binary_bytes(raw_bytes):
                try:
                    py_tree = ast.parse(
                        raw_bytes.decode("utf-8", errors="replace"), filename=py_rel
                    )
                except SyntaxError:
                    py_tree = None
                if py_tree is not None:
                    _index_module_into(py_tree, entry_idx)
            if py_index_cache is not None:
                py_index_cache[oid] = entry_idx
            _merge_code_index(idx, entry_idx)
        commit_code_index_holder.append(idx)
        return idx

    def _get_js_siblings(dir_rel: str) -> dict[str, str]:
        cached = js_siblings_by_dir.get(dir_rel)
        if cached is not None:
            return cached
        sibs: dict[str, str] = {}
        seen_in_blobs: set[str] = set()
        for b_path, b_bytes in blobs:
            if not (b_path.startswith(f"{FRONTEND_REL}/") and b_path.endswith(".js")):
                continue
            b_posix = PurePosixPath(b_path)
            b_dir = b_posix.parent.as_posix()
            if b_dir == ".":
                b_dir = ""
            if b_dir == dir_rel:
                seen_in_blobs.add(b_posix.name)
                if _is_binary_bytes(b_bytes):
                    sibs.pop(b_posix.name, None)
                else:
                    sibs[b_posix.name] = b_bytes.decode("utf-8", errors="replace")
        for sib_name, sib_oid in _list_commit_dir_js_blobs(
            eff_repo_root, commit_sha, dir_rel, eff_git_exe
        ).items():
            if sib_name in seen_in_blobs:
                continue
            sib_bytes = cat_file.read_blob(sib_oid)
            if sib_bytes is None or _is_binary_bytes(sib_bytes):
                continue
            sibs[sib_name] = sib_bytes.decode("utf-8", errors="replace")
        js_siblings_by_dir[dir_rel] = sibs
        return sibs

    strings_raw = cat_file.read_blob(f"{commit_sha}:{COMPONENT_REL}/strings.json")
    en_raw = cat_file.read_blob(f"{commit_sha}:{COMPONENT_REL}/translations/en.json")
    icons_raw = cat_file.read_blob(f"{commit_sha}:{COMPONENT_REL}/icons.json")
    services_raw = cat_file.read_blob(f"{commit_sha}:{COMPONENT_REL}/services.yaml")

    strings_data: dict[str, Any] | None = None
    if strings_raw is not None:
        try:
            loaded_str = json.loads(strings_raw.decode("utf-8"))
            if isinstance(loaded_str, dict):
                strings_data = loaded_str
        except (UnicodeDecodeError, json.JSONDecodeError):
            strings_data = None

    icons_data: dict[str, Any] | None = None
    if icons_raw is not None:
        try:
            loaded_ic = json.loads(icons_raw.decode("utf-8"))
            if isinstance(loaded_ic, dict):
                icons_data = loaded_ic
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

    audited_js_paths: set[str] = set()
    all_touched_js_dirs: set[str] = set(touched_js_dirs or ())

    for rel_path, blob_bytes in blobs:
        if _is_binary_bytes(blob_bytes) or _is_in_skip_dir(rel_path):
            continue
        text = blob_bytes.decode("utf-8", errors="replace")
        blob_findings: list[Finding] = []
        if rel_path.endswith(".py"):
            try:
                parsed_tree = ast.parse(text, filename=rel_path)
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
            snap_code_index = (
                _get_commit_code_index()
                if rel_path.startswith(f"{COMPONENT_REL}/")
                else None
            )
            blob_findings = audit_python_source(
                rel_path,
                text,
                strings_data=strings_data,
                icons_data=icons_data,
                services_data=services_data,
                code_index=snap_code_index,
                _tree=parsed_tree,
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
            js_dir = PurePosixPath(rel_path).parent.as_posix()
            if js_dir == ".":
                js_dir = ""
            all_touched_js_dirs.add(js_dir)
            audited_js_paths.add(rel_path)
            blob_findings = audit_js_source(
                rel_path,
                text,
                sibling_sources=_get_js_siblings(js_dir),
            )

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

    # Re-audit untouched same-directory sibling `.js` files whenever any `.js` file in that
    # directory was modified, replaced, or deleted so helper-only commits cannot weaken/break
    # consumers without being caught by Tier C. Pre-existing findings already present in an
    # untouched sibling at a parent snapshot are filtered out lazily so clean commits are not
    # blamed for unrelated pre-existing findings in untouched files.
    parent_js_siblings_cache: dict[tuple[str, str], dict[str, str]] = {}

    def _get_parent_js_siblings(p_sha: str, dir_rel: str) -> dict[str, str]:
        key = (p_sha, dir_rel)
        cached = parent_js_siblings_cache.get(key)
        if cached is not None:
            return cached
        p_sibs: dict[str, str] = {}
        for p_name, p_oid in _list_commit_dir_js_blobs(
            eff_repo_root, p_sha, dir_rel, eff_git_exe
        ).items():
            p_bytes = cat_file.read_blob(p_oid)
            if p_bytes is None or _is_binary_bytes(p_bytes):
                continue
            p_sibs[p_name] = p_bytes.decode("utf-8", errors="replace")
        parent_js_siblings_cache[key] = p_sibs
        return p_sibs

    for js_dir in sorted(all_touched_js_dirs):
        sibs = _get_js_siblings(js_dir)
        for sib_name in sorted(sibs):
            sib_rel = f"{js_dir}/{sib_name}" if js_dir else sib_name
            if sib_rel in audited_js_paths or _is_in_skip_dir(sib_rel):
                continue
            audited_js_paths.add(sib_rel)
            sib_findings = audit_js_source(sib_rel, sibs[sib_name], sibling_sources=sibs)
            if not sib_findings:
                continue
            if parent_shas:
                parent_counts: Counter[tuple[str, int, str]] = Counter()
                for p_sha in parent_shas:
                    p_sibs = _get_parent_js_siblings(p_sha, js_dir)
                    if sib_name not in p_sibs:
                        continue
                    p_findings = audit_js_source(
                        sib_rel, p_sibs[sib_name], sibling_sources=p_sibs
                    )
                    p_c: Counter[tuple[str, int, str]] = Counter(
                        (pf.rule, pf.line, pf.message) for pf in p_findings
                    )
                    for fk, cnt in p_c.items():
                        if cnt > parent_counts[fk]:
                            parent_counts[fk] = cnt
                filtered_sib: list[Finding] = []
                for bf in sib_findings:
                    fk = (bf.rule, bf.line, bf.message)
                    if parent_counts[fk] > 0:
                        parent_counts[fk] -= 1
                        continue
                    filtered_sib.append(bf)
                sib_findings = filtered_sib
            for bf in sib_findings:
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
        return f"{parent}.{node.attr}" if parent else ""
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


_EXACT_PATH_NAMES: Final[frozenset[str]] = frozenset(
    {"path", "file", "dir", "filepath", "dirpath", "basedir", "tmpdir"}
)
_PATH_NAME_SUFFIXES: Final[tuple[str, ...]] = (
    "_path",
    "_file",
    "_dir",
    "_filepath",
    "_dirpath",
)
_MUTATING_DICT_METHODS: Final[frozenset[str]] = frozenset(
    {"update", "setdefault", "pop", "popitem", "clear"}
)


def _is_path_identifier(name: str) -> bool:
    low = name.lower()
    stripped = low.lstrip("_")
    return stripped in _EXACT_PATH_NAMES or low.endswith(_PATH_NAME_SUFFIXES)


def _is_path_receiver(node: ast.expr) -> bool:
    """Return True if ``node`` looks like a ``pathlib.Path`` receiver without ``ast.unparse``."""
    if isinstance(node, ast.Call):
        return _call_name(node).rsplit(".", 1)[-1] == "Path"
    if isinstance(node, ast.Name):
        return _is_path_identifier(node.id)
    if isinstance(node, ast.Attribute):
        return _is_path_identifier(node.attr)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _is_path_receiver(node.left)
    return False


def _extract_target_var_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        out: list[str] = []
        for el in target.elts:
            out.extend(_extract_target_var_names(el))
        return out
    if isinstance(target, ast.Starred):
        return _extract_target_var_names(target.value)
    return []


def _func_param_names(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, ...]:
    names = [
        *(a.arg for a in fn.args.posonlyargs),
        *(a.arg for a in fn.args.args),
        *(a.arg for a in fn.args.kwonlyargs),
    ]
    if fn.args.vararg is not None:
        names.append(fn.args.vararg.arg)
    if fn.args.kwarg is not None:
        names.append(fn.args.kwarg.arg)
    return tuple(names)


def _collect_conservative_dict_bindings(
    stmts: Sequence[ast.stmt],
    *,
    param_names: Sequence[str] = (),
) -> tuple[dict[str, set[str]], set[str]]:
    """Collect single-assignment, unmutated dict literal bindings in a single function scope.

    Returns ``(safe_bindings, tainted_names)`` without descending into nested
    ``def`` / ``async def`` / ``class`` / ``lambda`` definitions. Pre-existing
    parameter names start with ``assign_count == 1`` so an unmodified parameter
    still resolves via caller-dict analysis while any conditional rebind
    (e.g. ``if ph is None: ph = {}``) becomes tainted rather than claiming an
    unconditional literal dict. Any variable with multiple assignments,
    non-literal bindings, branch rebinds, subscript writes/deletes, ``|=``
    aug-assigns, walrus/for/with/except/match bindings, or mutating dict calls
    (``.update``, ``.setdefault``, ``.pop``, ``.popitem``, ``.clear``) is
    conservatively tainted and excluded from ``safe_bindings``.
    """
    bindings: dict[str, set[str]] = {}
    assign_count: dict[str, int] = defaultdict(int)
    for pname in param_names:
        assign_count[pname] = 1
    tainted: set[str] = set()

    def _record(name: str, value: ast.expr | None) -> None:
        assign_count[name] += 1
        if assign_count[name] > 1:
            tainted.add(name)
            return
        keys = _dict_literal_keys(value) if value is not None else None
        if keys is not None:
            bindings[name] = keys
        else:
            tainted.add(name)

    def _visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            return
        if isinstance(node, ast.Assign):
            if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                _record(node.targets[0].id, node.value)
            else:
                for tgt in node.targets:
                    if isinstance(tgt, ast.Subscript) and isinstance(tgt.value, ast.Name):
                        tainted.add(tgt.value.id)
                    else:
                        tainted.update(_extract_target_var_names(tgt))
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name):
                if node.value is not None:
                    _record(node.target.id, node.value)
                else:
                    tainted.add(node.target.id)
            elif isinstance(node.target, ast.Subscript) and isinstance(node.target.value, ast.Name):
                tainted.add(node.target.value.id)
        elif isinstance(node, ast.AugAssign):
            if isinstance(node.target, ast.Name):
                tainted.add(node.target.id)
            elif isinstance(node.target, ast.Subscript) and isinstance(node.target.value, ast.Name):
                tainted.add(node.target.value.id)
        elif isinstance(node, ast.Delete):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    tainted.add(tgt.id)
                elif isinstance(tgt, ast.Subscript) and isinstance(tgt.value, ast.Name):
                    tainted.add(tgt.value.id)
        elif isinstance(node, ast.NamedExpr):
            tainted.add(node.target.id)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            tainted.update(_extract_target_var_names(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    tainted.update(_extract_target_var_names(item.optional_vars))
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                tainted.add(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)):
            if node.name:
                tainted.add(node.name)
        elif isinstance(node, ast.MatchMapping):
            if node.rest:
                tainted.add(node.rest)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.attr in _MUTATING_DICT_METHODS
        ):
            tainted.add(node.func.value.id)

        for child in ast.iter_child_nodes(node):
            _visit(child)

    for st in stmts:
        _visit(st)

    safe = {k: v for k, v in bindings.items() if k not in tainted}
    return safe, tainted


def _collect_helper_param_dict_keys(tree: ast.Module) -> dict[tuple[str, str], list[set[str]]]:
    """For module-level private helpers ``_fn(placeholders)``, collect caller dict keys conservatively."""
    func_params: dict[str, list[str]] = {}
    func_posonly: dict[str, frozenset[str]] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func_params[stmt.name] = [
                a.arg for a in (*stmt.args.posonlyargs, *stmt.args.args)
            ]
            func_posonly[stmt.name] = frozenset(a.arg for a in stmt.args.posonlyargs)
    if not func_params:
        return {}

    result: dict[tuple[str, str], list[set[str]]] = defaultdict(list)

    def _scope_bound_names(stmts: Sequence[ast.stmt]) -> set[str]:
        bound: set[str] = set()

        def _scan(n: ast.AST) -> None:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(n.name)
                return
            if isinstance(n, ast.Lambda):
                return
            if isinstance(n, ast.Assign):
                for tgt in n.targets:
                    bound.update(_extract_target_var_names(tgt))
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                bound.add(n.target.id)
            elif isinstance(n, ast.NamedExpr):
                bound.add(n.target.id)
            elif isinstance(n, (ast.For, ast.AsyncFor)):
                bound.update(_extract_target_var_names(n.target))
            elif isinstance(n, (ast.With, ast.AsyncWith)):
                for item in n.items:
                    if item.optional_vars is not None:
                        bound.update(_extract_target_var_names(item.optional_vars))
            elif isinstance(n, ast.ExceptHandler) and n.name:
                bound.add(n.name)
            elif isinstance(n, (ast.Import, ast.ImportFrom)):
                for alias in n.names:
                    bound.add(alias.asname or alias.name.split(".", 1)[0])
            for ch in ast.iter_child_nodes(n):
                _scan(ch)

        for st in stmts:
            _scan(st)
        return bound

    def _visit(
        node: ast.AST,
        local_dicts: dict[str, set[str]],
        shadowed: frozenset[str],
    ) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                _visit(dec, local_dicts, shadowed)
            for d_expr in (*node.args.defaults, *(k for k in node.args.kw_defaults if k is not None)):
                _visit(d_expr, local_dicts, shadowed)
            pnames = _func_param_names(node)
            fn_locals, _ = _collect_conservative_dict_bindings(
                node.body, param_names=pnames
            )
            fn_shadowed = shadowed | set(pnames) | _scope_bound_names(node.body)
            for child in node.body:
                _visit(child, fn_locals, fn_shadowed)
            return
        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                _visit(dec, local_dicts, shadowed)
            for base in node.bases:
                _visit(base, local_dicts, shadowed)
            for kw in node.keywords:
                _visit(kw.value, local_dicts, shadowed)
            cls_shadowed = shadowed | _scope_bound_names(node.body)
            for child in node.body:
                # In Python LEGB, a method's decorators & parameter defaults execute in
                # class scope (so they see class-body bindings), while the method body
                # skips enclosing class scope.
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for dec in child.decorator_list:
                        _visit(dec, {}, cls_shadowed)
                    for d_expr in (
                        *child.args.defaults,
                        *(k for k in child.args.kw_defaults if k is not None),
                    ):
                        _visit(d_expr, {}, cls_shadowed)
                    pnames = _func_param_names(child)
                    fn_locals, _ = _collect_conservative_dict_bindings(
                        child.body, param_names=pnames
                    )
                    fn_shadowed = shadowed | set(pnames) | _scope_bound_names(child.body)
                    for body_stmt in child.body:
                        _visit(body_stmt, fn_locals, fn_shadowed)
                else:
                    _visit(child, {}, cls_shadowed)
            return
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            callee = node.func.id
            if callee in func_params and callee not in shadowed:
                params = func_params[callee]
                posonly = func_posonly[callee]
                for idx, arg in enumerate(node.args):
                    if idx >= len(params) or isinstance(arg, ast.Starred):
                        break
                    keys = _dict_literal_keys(arg)
                    if keys is None and isinstance(arg, ast.Name):
                        keys = local_dicts.get(arg.id)
                    if keys is not None:
                        result[(callee, params[idx])].append(keys)
                for kw in node.keywords:
                    if kw.arg is None or kw.arg in posonly:
                        continue
                    keys = _dict_literal_keys(kw.value)
                    if keys is None and isinstance(kw.value, ast.Name):
                        keys = local_dicts.get(kw.value.id)
                    if keys is not None:
                        result[(callee, kw.arg)].append(keys)
        for child in ast.iter_child_nodes(node):
            _visit(child, local_dicts, shadowed)

    top_locals, _ = _collect_conservative_dict_bindings(tree.body)
    for stmt in tree.body:
        _visit(stmt, top_locals, frozenset())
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

    def ha_entity_bases(self, cls_name: str, seen: set[str] | None = None) -> set[str]:
        """Return all inherited Home Assistant entity base classes (from ``HA_ENTITY_BASES``)."""
        if seen is None:
            seen = set()
        if cls_name in seen:
            return set()
        seen.add(cls_name)
        bases_found: set[str] = set()
        if cls_name in HA_ENTITY_BASES:
            bases_found.add(cls_name)
        elif cls_name == "MyHOMEEntity":
            bases_found.add("Entity")
        for base in self.class_bases.get(cls_name, ()):
            if base in HA_ENTITY_BASES:
                bases_found.add(base)
            elif base == "MyHOMEEntity":
                bases_found.add("Entity")
            bases_found.update(self.ha_entity_bases(base, seen))
        return bases_found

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


def _merge_code_index(dst: RepoCodeIndex, src: RepoCodeIndex) -> None:
    dst.class_bases.update(src.class_bases)
    dst.class_has_entity_name.update(src.class_has_entity_name)
    dst.class_step_methods.update(src.class_step_methods)
    dst.const_strings.update(src.const_strings)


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
        # and platform-scoped HA `_attr_*` properties for FRENCK-ENT-09
        detected_dc_member: str | None = None
        detected_tkey: tuple[str, int] | None = None
        entity_attr_props: set[str] = set(HA_ENTITY_BASE_ATTR_PROPS["Entity"])
        for ha_base in code_index.ha_entity_bases(node.name):
            entity_attr_props.update(HA_ENTITY_BASE_ATTR_PROPS.get(ha_base, ()))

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
                elif is_prop and item.name in entity_attr_props:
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
                and _dotted_name(node.value.value)
                in {"hass.data", "self.hass.data", "self._hass.data"}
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
                and _call_name(node)
                in {
                    "hass.data.setdefault",
                    "self.hass.data.setdefault",
                    "self._hass.data.setdefault",
                }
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
                _FLOW_RETURN_CALLS = {
                    "self.async_show_form",
                    "self.async_create_entry",
                    "self.async_show_menu",
                }

                def _walk_step_stmts(
                    stmts: Sequence[ast.stmt], *, in_try_body: bool
                ) -> None:
                    for st in stmts:
                        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            continue
                        if isinstance(st, ast.Return):
                            if in_try_body and isinstance(st.value, ast.Call):
                                rc = _call_name(st.value)
                                if rc in _FLOW_RETURN_CALLS:
                                    findings.append(
                                        Finding(
                                            rule="FRENCK-CFG-05",
                                            path=rel_path,
                                            line=st.lineno,
                                            message=(
                                                f"Flow return '{rc}(...)' should be outside try: "
                                                "block (use else: or place after try/except)"
                                            ),
                                        )
                                    )
                        elif isinstance(st, (ast.Try, ast.TryStar)):
                            _walk_step_stmts(
                                st.body, in_try_body=in_try_body or bool(st.handlers)
                            )
                            for h in st.handlers:
                                _walk_step_stmts(h.body, in_try_body=in_try_body)
                            _walk_step_stmts(st.orelse, in_try_body=in_try_body)
                            _walk_step_stmts(st.finalbody, in_try_body=in_try_body)
                        elif isinstance(st, ast.Match):
                            for case in st.cases:
                                _walk_step_stmts(case.body, in_try_body=in_try_body)
                        else:
                            for attr in ("body", "orelse"):
                                sub_stmts = getattr(st, attr, None)
                                if isinstance(sub_stmts, list):
                                    _walk_step_stmts(sub_stmts, in_try_body=in_try_body)

                _walk_step_stmts(item.body, in_try_body=False)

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

    def _sub_mapping(m: Mapping[str, Any] | None, key: str) -> Mapping[str, Any]:
        if isinstance(m, Mapping):
            val = m.get(key)
            if isinstance(val, Mapping):
                return val
        return {}

    config_sec = _sub_mapping(strings_data, "config")
    options_sec = _sub_mapping(strings_data, "options")
    subentries = _sub_mapping(strings_data, "config_subentries")
    expose_sec = _sub_mapping(subentries, "expose")
    thermo_sec = _sub_mapping(subentries, "thermo_switch")
    motion_sec = _sub_mapping(subentries, "motion_sensor")
    config_errors = set(_sub_mapping(config_sec, "error").keys())
    config_aborts = set(_sub_mapping(config_sec, "abort").keys()) | HA_BUILTIN_ABORT_REASONS
    options_errors = set(_sub_mapping(options_sec, "error").keys())
    options_aborts = set(_sub_mapping(options_sec, "abort").keys()) | HA_BUILTIN_ABORT_REASONS
    expose_errors = set(_sub_mapping(expose_sec, "error").keys())
    expose_aborts = set(_sub_mapping(expose_sec, "abort").keys()) | HA_BUILTIN_ABORT_REASONS
    thermo_errors = set(_sub_mapping(thermo_sec, "error").keys())
    thermo_aborts = set(_sub_mapping(thermo_sec, "abort").keys()) | HA_BUILTIN_ABORT_REASONS
    motion_errors = set(_sub_mapping(motion_sec, "error").keys())
    motion_aborts = set(_sub_mapping(motion_sec, "abort").keys()) | HA_BUILTIN_ABORT_REASONS
    repair_errors: set[str] = set()
    repair_aborts: set[str] = set(HA_BUILTIN_ABORT_REASONS)
    for issue_obj in _sub_mapping(strings_data, "issues").values():
        if isinstance(issue_obj, Mapping):
            ff = _sub_mapping(issue_obj, "fix_flow")
            if ff:
                repair_errors.update(_sub_mapping(ff, "error").keys())
                repair_aborts.update(_sub_mapping(ff, "abort").keys())

    def _scope_tables_for_class(cls_name: str | None) -> tuple[set[str], set[str]]:
        if filename == "repairs.py":
            return repair_errors, repair_aborts
        if filename == "config_flow_expose.py":
            return expose_errors, expose_aborts
        if filename == "config_flow_thermo_switch.py":
            return thermo_errors, thermo_aborts
        if filename == "config_flow_motion_sensor.py":
            return motion_errors, motion_aborts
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
    def _strings_section(key: str) -> Mapping[str, Any] | None:
        if not isinstance(strings_data, Mapping):
            return None
        val = strings_data.get(key)
        return val if isinstance(val, Mapping) else {}

    st_exceptions = _strings_section("exceptions")
    st_selectors = _strings_section("selector")
    st_issues = _strings_section("issues")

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
            if isinstance(st, (ast.Try, ast.TryStar)):
                for h in st.handlers:
                    _check_stmt_list(h.body)
            elif isinstance(st, ast.Match):
                for case in st.cases:
                    _check_stmt_list(case.body)

    _check_stmt_list(tree.body)

    # Single-pass call checks: use flat `all_nodes` when no local-var placeholder resolution is needed
    def _check_call_node(
        node: ast.Call,
        cur_func_name: str | None,
        cur_locals: dict[str, set[str]],
        cur_tainted: set[str],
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
            elif isinstance(st_exceptions, Mapping):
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
                            if ph_expr.id not in cur_tainted:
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

    top_level_funcs: set[ast.AST] = {
        stmt
        for stmt in tree.body
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    def _visit_calls(
        node: ast.AST,
        cur_func_name: str | None,
        cur_locals: dict[str, set[str]],
        cur_tainted: set[str],
    ) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_locals, fn_tainted = _collect_conservative_dict_bindings(
                node.body, param_names=_func_param_names(node)
            )
            for dec in node.decorator_list:
                _visit_calls(dec, cur_func_name, cur_locals, cur_tainted)
            for d_expr in (*node.args.defaults, *(k for k in node.args.kw_defaults if k is not None)):
                _visit_calls(d_expr, cur_func_name, cur_locals, cur_tainted)
            callee_name = node.name if node in top_level_funcs else None
            for child in node.body:
                _visit_calls(child, callee_name, fn_locals, fn_tainted)
            return
        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                _visit_calls(dec, cur_func_name, cur_locals, cur_tainted)
            for child in node.body:
                _visit_calls(child, None, {}, set())
            return
        if isinstance(node, ast.Call):
            _check_call_node(node, cur_func_name, cur_locals, cur_tainted)
        for child in ast.iter_child_nodes(node):
            _visit_calls(child, cur_func_name, cur_locals, cur_tainted)

    if has_var_placeholders:
        top_locals, top_tainted = _collect_conservative_dict_bindings(tree.body)
        for stmt in tree.body:
            _visit_calls(stmt, None, top_locals, top_tainted)
    else:
        for node in all_nodes:
            if type(node) is ast.Call:
                _check_call_node(node, None, {}, set())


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
        is_services_register = cname.endswith("services.async_register") or (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "async_register"
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == "services"
        )
        if not is_services_register:
            continue
        # Exempt _AdminServiceRegistrar / admin_services.async_register
        if "admin" in cname.lower() or (
            isinstance(node.func, ast.Attribute)
            and any(
                (isinstance(sub, ast.Name) and "admin" in sub.id.lower())
                or (isinstance(sub, ast.Attribute) and "admin" in sub.attr.lower())
                for sub in ast.walk(node.func.value)
            )
        ):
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

    # Comment-based checks: # pylint:, bare # type: ignore (FRENCK-STY-02)
    if "pylint" in source or "type:" in source or "type :" in source:
        pylint_re = re.compile(r"#\s*pylint\s*:")
        bare_type_ignore_re = re.compile(r"#\s*type\s*:\s*ignore\b(?!\s*\[)")
        comment_lines: list[tuple[int, str]] = []
        try:
            for tok in tokenize.generate_tokens(io.StringIO(source).readline):
                if tok.type == tokenize.COMMENT:
                    comment_lines.append((tok.start[0], tok.string))
        except (tokenize.TokenError, IndentationError):
            for lineno, line in enumerate(lines, start=1):
                if "#" in line:
                    cmt = _extract_comment_tail(line)
                    if cmt:
                        comment_lines.append((lineno, cmt))
        for lineno, cmt in comment_lines:
            if "pylint" in cmt and pylint_re.search(cmt):
                _add(
                    Finding(
                        rule="FRENCK-STY-02",
                        path=rel_path,
                        line=lineno,
                        message="Remove legacy `# pylint:` directive",
                    )
                )
            if "ignore" in cmt and bare_type_ignore_re.search(cmt):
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
                dt_recv = _dotted_name(func.value) if attr in {"utcnow", "now"} else ""
                if (
                    attr in {"utcnow", "now"}
                    and dt_recv in {"datetime", "datetime.datetime", "dt.datetime"}
                ):
                    suggested = attr
                    if attr == "now":
                        tz_arg = node.args[0] if node.args else _keyword_arg(node, "tz")
                        if tz_arg is not None and _dotted_name(tz_arg).rsplit(".", 1)[-1].lower() == "utc":
                            suggested = "utcnow"
                    _add(
                        Finding(
                            rule="FRENCK-STY-05",
                            path=rel_path,
                            line=node.lineno,
                            message=(
                                f"Use dt_util.{suggested}() instead of "
                                f"{dt_recv}.{attr}({'UTC' if attr == 'now' and suggested == 'utcnow' else ''})"
                            ),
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
                        and _dotted_name(func.value)
                        in {"hass.data", "self.hass.data", "self._hass.data"}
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
                if root_chain in {"hass", "self.hass", "self._hass"} or root_chain.startswith(
                    ("hass.", "self.hass.", "self._hass.")
                ):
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
                and _dotted_name(node.value)
                in {"hass.data", "self.hass.data", "self._hass.data"}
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

    def _imported_optional_components(imp: ast.Import | ast.ImportFrom) -> list[str]:
        comps: list[str] = []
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
                    comps.append(comp)
        elif isinstance(imp, ast.Import):
            for alias in imp.names:
                for comp in OPTIONAL_HA_COMPONENTS:
                    if alias.name == f"homeassistant.components.{comp}" or alias.name.startswith(
                        f"homeassistant.components.{comp}."
                    ):
                        if comp not in comps:
                            comps.append(comp)
        return comps

    def _is_config_components_expr(expr: ast.expr) -> bool:
        return isinstance(expr, ast.Attribute) and _dotted_name(expr).endswith("config.components")

    def _positive_guarded_components(test: ast.expr) -> frozenset[str]:
        if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
            if (
                isinstance(test.ops[0], ast.In)
                and isinstance(test.left, ast.Constant)
                and isinstance(test.left.value, str)
                and test.left.value in OPTIONAL_HA_COMPONENTS
                and _is_config_components_expr(test.comparators[0])
            ):
                return frozenset({test.left.value})
            return frozenset()
        if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
            acc: set[str] = set()
            for v in test.values:
                acc.update(_positive_guarded_components(v))
            return frozenset(acc)
        return frozenset()

    def _negative_guarded_components(test: ast.expr) -> frozenset[str]:
        if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
            if (
                isinstance(test.ops[0], ast.NotIn)
                and isinstance(test.left, ast.Constant)
                and isinstance(test.left.value, str)
                and test.left.value in OPTIONAL_HA_COMPONENTS
                and _is_config_components_expr(test.comparators[0])
            ):
                return frozenset({test.left.value})
            return frozenset()
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            return _positive_guarded_components(test.operand)
        if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
            acc: set[str] = set()
            for v in test.values:
                acc.update(_negative_guarded_components(v))
            return frozenset(acc)
        return frozenset()

    def _block_always_exits(stmts: Sequence[ast.stmt]) -> bool:
        return bool(stmts) and isinstance(stmts[-1], (ast.Return, ast.Raise, ast.Continue, ast.Break))

    def _is_type_checking_test(test: ast.expr) -> bool:
        return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
            isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
        )

    # Components checked against hass.config.components at runtime anywhere in the module
    # (strictly excluding dead `if TYPE_CHECKING:` branches).
    module_guarded_components: set[str] = set()

    def _collect_runtime_guarded_components(stmts: Sequence[ast.stmt]) -> None:
        for st in stmts:
            if isinstance(st, ast.If):
                if _is_type_checking_test(st.test):
                    _collect_runtime_guarded_components(st.orelse)
                    continue
                module_guarded_components.update(_positive_guarded_components(st.test))
                if st.orelse or _block_always_exits(st.body):
                    module_guarded_components.update(_negative_guarded_components(st.test))
                _collect_runtime_guarded_components(st.body)
                _collect_runtime_guarded_components(st.orelse)
            elif isinstance(st, (ast.Try, ast.TryStar)):
                _collect_runtime_guarded_components(st.body)
                for h in st.handlers:
                    _collect_runtime_guarded_components(h.body)
                _collect_runtime_guarded_components(st.orelse)
                _collect_runtime_guarded_components(st.finalbody)
            elif isinstance(st, ast.Match):
                for case in st.cases:
                    _collect_runtime_guarded_components(case.body)
            else:
                for attr in ("body", "orelse"):
                    sub = getattr(st, attr, None)
                    if isinstance(sub, list):
                        _collect_runtime_guarded_components(sub)

    _collect_runtime_guarded_components(tree.body)

    def _check_optional_import_node(
        imp: ast.Import | ast.ImportFrom,
        *,
        in_type_checking: bool,
        in_func: bool,
        guarded_components: frozenset[str],
    ) -> tuple[list[str], bool]:
        """Return ``(optional_comps, all_guarded)`` and emit findings for unguarded optional imports."""
        comps = _imported_optional_components(imp)
        if not comps:
            return [], False
        if in_type_checking:
            return comps, True
        all_guarded = True
        for comp in comps:
            if comp in guarded_components:
                continue
            # Core built-in `frontend` module may be imported at top-level when runtime usage
            # is guarded by `hass.config.components`.
            if not in_func and comp == "frontend" and "frontend" in module_guarded_components:
                continue
            all_guarded = False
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
        return comps, all_guarded

    has_cb_registrar = any(reg in source for reg in CALLBACK_REGISTRARS)
    has_blocking_io = any(h in source for h in _BLOCKING_IO_HINTS)

    def _is_path_single_target_call(call: ast.Call) -> bool:
        """Path.replace(target) / Path.rename(target) take 1 target arg; str.replace takes 2-3."""
        if len(call.args) == 1 and not call.keywords:
            return True
        return (
            len(call.args) == 0
            and len(call.keywords) == 1
            and call.keywords[0].arg == "target"
        )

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

        def _walk_expr(sub: ast.AST, *, bio_active: bool) -> None:
            if isinstance(sub, ast.Lambda):
                # Default argument expressions execute eagerly in enclosing async scope;
                # the lambda body itself is a synchronous callable (e.g. passed to executor).
                for default_expr in (*sub.args.defaults, *sub.args.kw_defaults):
                    if default_expr is not None:
                        _walk_expr(default_expr, bio_active=bio_active)
                _walk_expr(sub.body, bio_active=False)
                return

            if isinstance(sub, ast.Call):
                cname = _call_name(sub)
                if has_cb_registrar:
                    if isinstance(sub.func, ast.Name):
                        short = sub.func.id
                    elif isinstance(sub.func, ast.Attribute):
                        short = sub.func.attr
                    else:
                        short = ""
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
                if bio_active:
                    if isinstance(sub.func, ast.Name) and sub.func.id == "open":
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
                        and (
                            sub.func.attr not in {"replace", "rename"}
                            or _is_path_single_target_call(sub)
                        )
                    ):
                        _add(
                            Finding(
                                rule="FRENCK-STY-07",
                                path=rel_path,
                                line=sub.lineno,
                                message=f"Blocking Path.{sub.func.attr}() inside async def; offload to executor",
                            )
                        )

            for child in ast.iter_child_nodes(sub):
                _walk_expr(child, bio_active=bio_active)

        _walk_expr(expr, bio_active=check_bio)

    def _walk_scope(
        stmts: Sequence[ast.stmt],
        *,
        in_func: bool,
        in_async: bool,
        in_type_checking: bool,
        guarded_components: frozenset[str],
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

        active_guarded = guarded_components
        for stmt in stmts:
            stype = type(stmt)
            if stype in (ast.Import, ast.ImportFrom):
                opt_comps, opt_guarded = _check_optional_import_node(
                    stmt,
                    in_type_checking=in_type_checking,
                    in_func=in_func,
                    guarded_components=active_guarded,
                )
                if in_func and not in_type_checking and not (opt_comps and opt_guarded):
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
                is_tc = _is_type_checking_test(stmt.test)
                pos_comps = _positive_guarded_components(stmt.test)
                neg_comps = _negative_guarded_components(stmt.test)
                _walk_scope(
                    stmt.body,
                    in_func=in_func,
                    in_async=in_async,
                    in_type_checking=in_type_checking or is_tc,
                    guarded_components=active_guarded | pos_comps,
                    cls_name=cls_name,
                    local_defs=block_defs,
                )
                _walk_scope(
                    stmt.orelse,
                    in_func=in_func,
                    in_async=in_async,
                    in_type_checking=in_type_checking,
                    guarded_components=active_guarded | neg_comps,
                    cls_name=cls_name,
                    local_defs=block_defs,
                )
                if neg_comps and _block_always_exits(stmt.body):
                    active_guarded = active_guarded | neg_comps
            elif stype in (ast.FunctionDef, ast.AsyncFunctionDef):
                if in_async or has_cb_registrar:
                    for eager_expr in (
                        *stmt.decorator_list,
                        *stmt.args.defaults,
                        *(d for d in stmt.args.kw_defaults if d is not None),
                    ):
                        _check_expr_in_scope(
                            eager_expr, in_async=in_async, cls_name=cls_name, local_defs=block_defs
                        )
                _walk_scope(
                    stmt.body,
                    in_func=True,
                    in_async=stype is ast.AsyncFunctionDef,
                    in_type_checking=in_type_checking,
                    guarded_components=active_guarded,
                    cls_name=cls_name,
                    local_defs=block_defs,
                )
            elif stype is ast.ClassDef:
                if in_async or has_cb_registrar:
                    for eager_expr in (
                        *stmt.decorator_list,
                        *stmt.bases,
                        *(kw.value for kw in stmt.keywords),
                    ):
                        _check_expr_in_scope(
                            eager_expr, in_async=in_async, cls_name=cls_name, local_defs=block_defs
                        )
                _walk_scope(
                    stmt.body,
                    in_func=in_func,
                    in_async=in_async,
                    in_type_checking=in_type_checking,
                    guarded_components=active_guarded,
                    cls_name=stmt.name,
                    local_defs={},
                )
            elif stype in (ast.Try, ast.TryStar):
                catches_import_err = any(
                    _expr_mentions_name(h.type, "ImportError")
                    or _expr_mentions_name(h.type, "ModuleNotFoundError")
                    for h in stmt.handlers
                )
                catches_cancelled_earlier = False
                _walk_scope(
                    stmt.body,
                    in_func=in_func,
                    in_async=in_async,
                    in_type_checking=in_type_checking,
                    guarded_components=(
                        active_guarded | OPTIONAL_HA_COMPONENTS
                        if catches_import_err
                        else active_guarded
                    ),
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
                        guarded_components=active_guarded,
                        cls_name=cls_name,
                        local_defs=block_defs,
                    )
                _walk_scope(
                    stmt.orelse,
                    in_func=in_func,
                    in_async=in_async,
                    in_type_checking=in_type_checking,
                    guarded_components=active_guarded,
                    cls_name=cls_name,
                    local_defs=block_defs,
                )
                _walk_scope(
                    stmt.finalbody,
                    in_func=in_func,
                    in_async=in_async,
                    in_type_checking=in_type_checking,
                    guarded_components=active_guarded,
                    cls_name=cls_name,
                    local_defs=block_defs,
                )
            elif stype is ast.Match:
                if in_async or has_cb_registrar:
                    _check_expr_in_scope(
                        stmt.subject, in_async=in_async, cls_name=cls_name, local_defs=block_defs
                    )
                for case in stmt.cases:
                    if case.guard is not None and (in_async or has_cb_registrar):
                        _check_expr_in_scope(
                            case.guard, in_async=in_async, cls_name=cls_name, local_defs=block_defs
                        )
                    _walk_scope(
                        case.body,
                        in_func=in_func,
                        in_async=in_async,
                        in_type_checking=in_type_checking,
                        guarded_components=active_guarded,
                        cls_name=cls_name,
                        local_defs=block_defs,
                    )
            else:
                if in_async or has_cb_registrar:
                    # Check expressions on this statement without descending into compound child bodies twice
                    for field_name, field_val in ast.iter_fields(stmt):
                        if field_name in {"body", "orelse", "finalbody", "handlers", "cases"}:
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
                            guarded_components=active_guarded,
                            cls_name=cls_name,
                            local_defs=block_defs,
                        )

    _walk_scope(
        tree.body,
        in_func=False,
        in_async=False,
        in_type_checking=False,
        guarded_components=frozenset(),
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
            if isinstance(node.func, ast.Name):
                short = node.func.id
            elif isinstance(node.func, ast.Attribute):
                short = node.func.attr
            else:
                short = ""

            # FRENCK-TST-01: Direct async_setup_entry / async_unload_entry calls (W7421)
            # Exclude hass.config_entries.async_setup / self.* / super()
            if short in {"async_setup_entry", "async_unload_entry"}:
                is_super_call = (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Call)
                    and isinstance(node.func.value.func, ast.Name)
                    and node.func.value.func.id == "super"
                )
                if isinstance(node.func, ast.Name) or (
                    isinstance(node.func, ast.Attribute)
                    and not is_super_call
                    and not cname.startswith(("hass.config_entries.", "self.", "super."))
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
            if cname == "pytest.mark.parametrize":
                argnames = node.args[0] if len(node.args) >= 1 else _keyword_arg(node, "argnames")
                argvalues = node.args[1] if len(node.args) >= 2 else _keyword_arg(node, "argvalues")
                if argnames is not None and argvalues is not None:
                    arg_count = _parametrize_arg_count(argnames)
                    # PT006: comma-separated string (multi-param) or list for argnames -> prefer tuple
                    if (
                        isinstance(argnames, ast.Constant)
                        and isinstance(argnames.value, str)
                        and "," in argnames.value
                        and arg_count is not None
                        and arg_count > 1
                    ):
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
                    # PT007: list/tuple of lists for multi-parameter argvalues -> prefer list of tuples.
                    # Single-parameter parametrize (`arg_count == 1`) with list values is valid Python!
                    if (
                        arg_count is not None
                        and arg_count > 1
                        and isinstance(argvalues, (ast.List, ast.Tuple))
                        and argvalues.elts
                        and any(isinstance(el, ast.List) for el in argvalues.elts)
                    ):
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


def _parametrize_arg_count(argnames: ast.expr) -> int | None:
    """Return static parameter count for ``pytest.mark.parametrize`` ``argnames``, or None if dynamic."""
    if isinstance(argnames, ast.Constant) and isinstance(argnames.value, str):
        return len([part for part in argnames.value.split(",") if part.strip()])
    if isinstance(argnames, (ast.Tuple, ast.List)):
        return len(argnames.elts)
    return None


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

        # 1. target.entity must specify integration: myhome (including empty/null/non-mapping forms)
        target = svc_def.get("target")
        if isinstance(target, Mapping) and "entity" in target:
            ent_target = target["entity"]
            t_line = svc_key_lines.get("target", svc_line)
            if isinstance(ent_target, list):
                if not ent_target:
                    findings.append(
                        Finding(
                            rule="FRENCK-SVC-01",
                            path=rel_path,
                            line=t_line,
                            message=f"Service '{svc_name}' target.entity must specify `integration: myhome`",
                        )
                    )
                else:
                    for entry in ent_target:
                        if not isinstance(entry, Mapping) or entry.get("integration") != "myhome":
                            findings.append(
                                Finding(
                                    rule="FRENCK-SVC-01",
                                    path=rel_path,
                                    line=t_line,
                                    message=f"Service '{svc_name}' target.entity must specify `integration: myhome`",
                                )
                            )
            elif not isinstance(ent_target, Mapping) or ent_target.get("integration") != "myhome":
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

    if raw_text:
        return _filter_yaml_findings(findings, raw_text)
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

    raw_lines = raw_text.splitlines() if raw_text else []
    yaml_comments: dict[int, str] | None = (
        _extract_yaml_comments_by_line(raw_text)
        if (raw_text and "frenck-ignore" in raw_text.lower())
        else {}
    )

    # 3. Unguarded Jinja `| int` / `| float` / `| bool` filters without defaults.
    # Slice each scalar's exact raw YAML span (skipping block scalar headers like `>- # ...`),
    # collect genuine top-level `{# ... #}` Jinja comments and mask quoted Jinja string literals
    # while preserving `\n`, and compute exact 1-based line numbers directly from raw byte offsets.
    def _walk_jinja(obj: Any) -> None:
        if isinstance(obj, Mapping):
            for v in obj.values():
                _walk_jinja(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk_jinja(item)
        elif isinstance(obj, str) and ("{{" in obj or "{%" in obj):
            header_line: int = getattr(obj, "line", 1)
            base_line: int = header_line
            start_idx: int = getattr(obj, "start_index", 0)
            end_idx: int = getattr(obj, "end_index", 0)
            style: str | None = getattr(obj, "style", None)
            is_block_scalar = style in (">", "|")
            if raw_text and 0 <= start_idx < end_idx <= len(raw_text):
                raw_slice = raw_text[start_idx:end_idx]
                if is_block_scalar:
                    nl = raw_slice.find("\n")
                    if nl != -1:
                        raw_slice = raw_slice[nl + 1 :]
                        base_line += 1
            else:
                raw_slice = str(obj)
            if is_block_scalar and yaml_comments is not None:
                header_suppressed = _comment_suppresses_rule(
                    yaml_comments.get(header_line, ""), "FRENCK-TRN-05", allow_noqa=False
                )
            else:
                header_suppressed = is_block_scalar and is_noqa_suppressed(
                    raw_lines,
                    header_line,
                    "FRENCK-TRN-05",
                    yaml_mode=True,
                    allow_noqa=False,
                )
            jinja_comments: list[tuple[int, int, str]] = []
            blocks = _scan_yaml_jinja_blocks(raw_slice, style, comments_out=jinja_comments)
            jinja_cmts_by_line: dict[int, list[str]] = defaultdict(list)
            for c_start, c_end, c_text in jinja_comments:
                if "frenck-ignore" not in c_text.lower():
                    continue
                c_start_ln = base_line + raw_slice[:c_start].count("\n")
                c_end_ln = base_line + raw_slice[:c_end].count("\n")
                for ln in range(c_start_ln, c_end_ln + 1):
                    jinja_cmts_by_line[ln].append(c_text)
            for blk_start, masked_blk in blocks:
                for m in UNGUARDED_JINJA_FILTER_RE.finditer(masked_blk):
                    exact_line = base_line + raw_slice[: blk_start + m.start(1)].count("\n")
                    if header_suppressed:
                        continue
                    line_jcmts = jinja_cmts_by_line.get(exact_line)
                    if line_jcmts and _comment_suppresses_rule(
                        "\n".join(line_jcmts), "FRENCK-TRN-05", allow_noqa=False
                    ):
                        continue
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

    if raw_text:
        return _filter_yaml_findings(findings, raw_text, yaml_comments=yaml_comments)
    return findings


def _scan_yaml_jinja_blocks(
    raw_slice: str,
    style: str | None,
    *,
    comments_out: list[tuple[int, int, str]] | None = None,
) -> list[tuple[int, str]]:
    """Extract ``(start_offset, masked_block_text)`` for Jinja ``{{...}}`` / ``{%...%}`` blocks.

    Skips top-level ``{# ... #}`` Jinja comments (optionally appending closed comment spans
    ``(start, end, text)`` to ``comments_out``) and masks quoted string literals inside Jinja
    expressions with spaces (preserving ``\n``) so filters or comment tokens inside strings
    never match and offset-to-line arithmetic stays 100% exact.
    """
    blocks: list[tuple[int, str]] = []
    n = len(raw_slice)
    i = 0
    while i < n:
        two = raw_slice[i : i + 2]
        if two == "{#":
            end_cmt = raw_slice.find("#}", i + 2)
            if end_cmt == -1:
                i = n
            else:
                cmt_end = end_cmt + 2
                if comments_out is not None:
                    comments_out.append((i, cmt_end, raw_slice[i:cmt_end]))
                i = cmt_end
            continue
        if two in ("{{", "{%"):
            close_tok = "}}" if two == "{{" else "%}"
            blk_start = i
            chars: list[str] = [raw_slice[i], raw_slice[i + 1]]
            i += 2
            while i < n:
                if raw_slice[i : i + 2] == close_tok:
                    chars.append(raw_slice[i])
                    chars.append(raw_slice[i + 1])
                    i += 2
                    break
                ch = raw_slice[i]
                # YAML double-quoted scalar: `\"` encodes a literal Jinja double-quote,
                # while `\\\"` encodes `\"` (escaped quote inside the Jinja string) and
                # `\\\\` encodes `\\` (escaped backslash inside the Jinja string).
                if style == '"' and ch == "\\" and i + 1 < n and raw_slice[i + 1] == '"':
                    chars.extend((" ", " "))
                    i += 2
                    while i < n:
                        if raw_slice[i : i + 4] in ("\\\\\\\\", '\\\\\\"'):
                            chars.extend((" ", " ", " ", " "))
                            i += 4
                            continue
                        if raw_slice[i] == "\\" and i + 1 < n and raw_slice[i + 1] == '"':
                            chars.extend((" ", " "))
                            i += 2
                            break
                        if raw_slice[i] == "\\" and i + 1 < n:
                            chars.append(" ")
                            chars.append("\n" if raw_slice[i + 1] == "\n" else " ")
                            i += 2
                            continue
                        chars.append("\n" if raw_slice[i] == "\n" else " ")
                        i += 1
                    continue
                # YAML single-quoted scalar: `''` encodes a literal Jinja single-quote,
                # while `\''` encodes `\'` (escaped quote inside the Jinja string).
                if style == "'" and raw_slice[i : i + 2] == "''":
                    chars.extend((" ", " "))
                    i += 2
                    while i < n:
                        if raw_slice[i : i + 3] == "\\''":
                            chars.extend((" ", " ", " "))
                            i += 3
                            continue
                        if raw_slice[i] == "\\" and i + 1 < n:
                            chars.append(" ")
                            chars.append("\n" if raw_slice[i + 1] == "\n" else " ")
                            i += 2
                            continue
                        if raw_slice[i : i + 2] == "''":
                            chars.extend((" ", " "))
                            i += 2
                            break
                        chars.append("\n" if raw_slice[i] == "\n" else " ")
                        i += 1
                    continue
                # Standard Jinja single/double-quoted string literal
                if ch in ("'", '"') and not (style == ch and (i == 0 or i == n - 1)):
                    q = ch
                    chars.append(" ")
                    i += 1
                    while i < n:
                        c = raw_slice[i]
                        # Inside a YAML double-quoted scalar, Jinja `\'` is written `\\'`
                        # (3 raw chars) and Jinja `\\` is written `\\\\` (4 raw chars).
                        if style == '"' and q == "'":
                            if raw_slice[i : i + 4] == "\\\\\\\\":
                                chars.extend((" ", " ", " ", " "))
                                i += 4
                                continue
                            if raw_slice[i : i + 3] == "\\\\'":
                                chars.extend((" ", " ", " "))
                                i += 3
                                continue
                        if c == "\\" and i + 1 < n:
                            chars.append(" ")
                            chars.append("\n" if raw_slice[i + 1] == "\n" else " ")
                            i += 2
                            continue
                        chars.append("\n" if c == "\n" else " ")
                        i += 1
                        if c == q:
                            break
                    continue
                chars.append(ch)
                i += 1
            blocks.append((blk_start, "".join(chars)))
            continue
        i += 1
    return blocks


# ---------------------------------------------------------------------------
# Tier B: Lexed Sink-Aware JS XSS Auditor with 1-Hop Helper Resolution (FRENCK-STY-07)
# ---------------------------------------------------------------------------

_JS_REGEX_PREV_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "",
        "=",
        "(",
        "[",
        "{",
        ",",
        ";",
        ":",
        "?",
        "!",
        "&",
        "|",
        "^",
        "~",
        "+",
        "-",
        "*",
        "/",
        "%",
        "<",
        ">",
        "=>",
        "return",
        "case",
        "throw",
        "in",
        "of",
        "typeof",
        "void",
        "delete",
        "await",
        "yield",
        "new",
        "else",
        "do",
        "ctrl)",
        "block}",
    }
)
_JS_EXPR_BRACE_PREV_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "=",
        "(",
        "[",
        ",",
        ":",
        "?",
        "!",
        "&",
        "|",
        "^",
        "~",
        "+",
        "-",
        "*",
        "/",
        "%",
        "<",
        ">",
        "return",
        "throw",
        "yield",
        "await",
        "case",
        "in",
        "of",
        "typeof",
        "void",
        "delete",
        "new",
    }
)
_JS_MAX_EXPR_DEPTH: Final = 64
_JS_CONTROL_KEYWORDS: Final[frozenset[str]] = frozenset(
    {
        "if",
        "for",
        "while",
        "switch",
        "catch",
        "with",
        "return",
        "throw",
        "new",
        "typeof",
        "void",
        "delete",
        "await",
        "yield",
        "else",
        "do",
        "try",
        "finally",
        "class",
        "function",
        "const",
        "let",
        "var",
        "import",
        "export",
        "case",
        "default",
        "break",
        "continue",
    }
)
_JS_BUILTIN_ESCAPERS: Final[frozenset[str]] = frozenset(
    {
        "escapeHtml",
        "esc",
        "_escapeHtml",
        "this._escapeHtml",
        "escapeText",
        "encodeURIComponent",
    }
)
_JS_NUMERIC_CALLEES: Final[frozenset[str]] = frozenset(
    {"Number", "parseInt", "parseFloat", "Date.now"}
)
_JS_BOOL_METHODS: Final[frozenset[str]] = frozenset(
    {"has", "includes", "some", "every", "startsWith", "endsWith", "test"}
)
_JS_BOOL_CALLEES: Final[frozenset[str]] = frozenset(
    {"Array.isArray", "Number.isFinite", "Number.isNaN", "isNaN", "Boolean"}
)
_JS_IDENT_RE: Final = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
_JS_MEMBER_IDENT_RE: Final = re.compile(r"^#?[A-Za-z_$][A-Za-z0-9_$]*$")
_JS_NUMBER_RE: Final = re.compile(r"^(?:0[xXoObB][0-9A-Fa-f_]+|\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)$")
_JS_CHARCLASS_REGEX_RE: Final = re.compile(r"^/\[([^\]]+)\]/([a-zA-Z]*)$")
_JS_SINGLE_CHAR_REGEX_RE: Final = re.compile(r"^/\\?([^/\[\\])/([a-zA-Z]*)$")
_JS_REPLACE_BACKREF_RE: Final = re.compile(r"\$(?:[&`'<]|[0-9])")


def _regex_html_escaped_chars(regex_text: str) -> frozenset[str]:
    """Return HTML-special characters globally (non-sticky) matched by ``regex_text``."""
    txt = regex_text.strip()
    m = _JS_CHARCLASS_REGEX_RE.match(txt)
    if m is not None:
        cls_body, flags = m.group(1), m.group(2)
        if "g" not in flags or "y" in flags or cls_body.startswith("^"):
            return frozenset()
        return frozenset(ch for ch in ("&", "<", ">", '"', "'") if ch in cls_body)
    m2 = _JS_SINGLE_CHAR_REGEX_RE.match(txt)
    if m2 is not None:
        ch, flags = m2.group(1), m2.group(2)
        if "g" not in flags or "y" in flags:
            return frozenset()
        return frozenset({ch}) if ch in {"&", "<", ">", '"', "'"} else frozenset()
    return frozenset()


def _is_full_html_escape_regex(regex_text: str) -> bool:
    """Return True iff ``regex_text`` is a global non-sticky char-class regex covering ``< > " '``."""
    return {"<", ">", '"', "'"}.issubset(_regex_html_escaped_chars(regex_text))


def _lex_js(raw_text: str) -> tuple[str, dict[int, list[str]], list[int]]:
    """Lex JavaScript into a same-length masked string plus per-line comments and line-start offsets.

    Comments, string literal interiors, regex literal interiors, and static template
    literal text are replaced with spaces (preserving ``\n``) while keeping ``${...}``
    template interpolation code intact at exact character offsets.
    """
    n = len(raw_text)
    out: list[str] = [" "] * n
    line_comments: dict[int, list[str]] = defaultdict(list)
    line_starts: list[int] = [0]
    line = 1
    i = 0
    last_sig = ""
    prev_was_dot = False
    # Stack entries: "code" for `{...}`, "template" for `${...}` inside template literal
    brace_stack: list[str] = []
    # Paren stack: True when matching `(` followed `if`/`while`/`for`/`with` so `/` after `)` is a regex
    paren_ctrl_stack: list[bool] = []

    def _emit_space_preserving_nl(start: int, end: int) -> None:
        nonlocal line
        for k in range(start, end):
            if raw_text[k] == "\n":
                out[k] = "\n"
                line += 1
                line_starts.append(k + 1)

    def _scan_template_static() -> None:
        nonlocal i, line, last_sig
        while i < n:
            ch = raw_text[i]
            if ch == "\\":
                if i + 1 < n and raw_text[i + 1] == "\n":
                    out[i + 1] = "\n"
                    line += 1
                    line_starts.append(i + 2)
                i += 2
                continue
            if ch == "\n":
                out[i] = "\n"
                line += 1
                line_starts.append(i + 1)
                i += 1
                continue
            if ch == "`":
                out[i] = "`"
                i += 1
                last_sig = "`"
                return
            if ch == "$" and i + 1 < n and raw_text[i + 1] == "{":
                out[i] = "$"
                out[i + 1] = "{"
                i += 2
                brace_stack.append("template")
                last_sig = "{"
                return
            i += 1

    while i < n:
        ch = raw_text[i]
        if ch == "\n":
            out[i] = "\n"
            line += 1
            line_starts.append(i + 1)
            i += 1
            continue
        if ch in (" ", "\t", "\r", "\f", "\v"):
            out[i] = ch
            i += 1
            continue
        # Line comment //
        if ch == "/" and i + 1 < n and raw_text[i + 1] == "/":
            nl = raw_text.find("\n", i + 2)
            end = n if nl == -1 else nl
            line_comments[line].append(raw_text[i:end])
            i = end
            continue
        # Block comment /* ... */
        if ch == "/" and i + 1 < n and raw_text[i + 1] == "*":
            end = raw_text.find("*/", i + 2)
            end = n if end == -1 else end + 2
            cmt_text = raw_text[i:end]
            start_ln = line
            _emit_space_preserving_nl(i, end)
            for ln in range(start_ln, line + 1):
                line_comments[ln].append(cmt_text)
            i = end
            continue
        # String literal "..." or '...'
        if ch in ('"', "'"):
            q = ch
            out[i] = q
            i += 1
            while i < n:
                c = raw_text[i]
                if c == "\\":
                    if i + 1 < n and raw_text[i + 1] == "\n":
                        out[i + 1] = "\n"
                        line += 1
                        line_starts.append(i + 2)
                    i += 2
                    continue
                if c == "\n":
                    out[i] = "\n"
                    line += 1
                    line_starts.append(i + 1)
                    i += 1
                    continue
                if c == q:
                    out[i] = q
                    i += 1
                    break
                i += 1
            last_sig = q
            continue
        # Template literal `...`
        if ch == "`":
            out[i] = "`"
            i += 1
            _scan_template_static()
            continue
        # Regex literal vs division operator `/`
        if ch == "/" and last_sig in _JS_REGEX_PREV_TOKENS:
            j = i + 1
            in_class = False
            closed = False
            while j < n:
                c = raw_text[j]
                if c == "\n":
                    break
                if c == "\\":
                    j += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]":
                    in_class = False
                elif c == "/" and not in_class:
                    j += 1
                    while j < n and raw_text[j].isalpha():
                        j += 1
                    closed = True
                    break
                j += 1
            if closed:
                # Mask regex literal delimiters/body/flags with non-space sentinel `\x01`
                # at exact span endpoints so `/` is never misparsed as numeric division
                # while `_trim_span` preserves exact `raw_text[s:e]` offsets.
                out[i] = "\x01"
                out[j - 1] = "\x01"
                i = j
                last_sig = "regex"
                prev_was_dot = False
                continue
            # Unclosed `/` was not a regex literal; treat as division operator
            out[i] = "/"
            i += 1
            last_sig = "/"
            prev_was_dot = False
            continue
        # Braces (distinguish template `${...}`, statement block `{...}`, and object literal `{...}`)
        if ch == "{":
            out[i] = "{"
            brace_kind = "obj" if last_sig in _JS_EXPR_BRACE_PREV_TOKENS else "block"
            brace_stack.append(brace_kind)
            i += 1
            last_sig = "{"
            prev_was_dot = False
            continue
        if ch == "}":
            out[i] = "}"
            i += 1
            if brace_stack and brace_stack[-1] == "template":
                brace_stack.pop()
                _scan_template_static()
            else:
                popped = brace_stack.pop() if brace_stack else "block"
                last_sig = "block}" if popped == "block" else "obj}"
            prev_was_dot = False
            continue
        # Arrow `=>`
        if ch == "=" and i + 1 < n and raw_text[i + 1] == ">":
            out[i] = "="
            out[i + 1] = ">"
            i += 2
            last_sig = "=>"
            prev_was_dot = False
            continue
        # Postfix/prefix `++` and `--` (must NOT leave `+`/`-` in `last_sig`, so `a++ / b` is division!)
        if ch in ("+", "-") and i + 1 < n and raw_text[i + 1] == ch:
            out[i] = ch
            out[i + 1] = ch
            i += 2
            last_sig = ch * 2
            prev_was_dot = False
            continue
        # Identifiers & keywords
        if ch.isalpha() or ch in ("_", "$"):
            j = i + 1
            while j < n and (raw_text[j].isalnum() or raw_text[j] in ("_", "$")):
                j += 1
            tok = raw_text[i:j]
            for k in range(i, j):
                out[k] = raw_text[k]
            i = j
            last_sig = ".prop" if prev_was_dot else tok
            prev_was_dot = False
            continue
        # Numbers
        if ch.isdigit():
            j = i + 1
            while j < n and (raw_text[j].isalnum() or raw_text[j] in (".", "_")):
                j += 1
            for k in range(i, j):
                out[k] = raw_text[k]
            i = j
            last_sig = "0"
            prev_was_dot = False
            continue
        # Parentheses tracking for control statements (`if (x) /re/.test(y)`)
        if ch == "(":
            out[i] = "("
            paren_ctrl_stack.append(last_sig in {"if", "while", "for", "with"})
            i += 1
            last_sig = "("
            prev_was_dot = False
            continue
        if ch == ")":
            out[i] = ")"
            is_ctrl = paren_ctrl_stack.pop() if paren_ctrl_stack else False
            i += 1
            last_sig = "ctrl)" if is_ctrl else ")"
            prev_was_dot = False
            continue
        # Punctuation / operators
        out[i] = ch
        i += 1
        last_sig = ch
        prev_was_dot = ch == "."

    return "".join(out), line_comments, line_starts


def _js_offset_to_line(line_starts: list[int], offset: int) -> int:
    return bisect.bisect_right(line_starts, offset)


def _find_matching_delim(masked: str, open_pos: int, open_ch: str, close_ch: str) -> int:
    """Return index of matching ``close_ch`` for ``open_ch`` at ``open_pos``, or -1."""
    n = len(masked)
    if open_pos >= n or masked[open_pos] != open_ch:
        return -1
    depth = 1
    i = open_pos + 1
    while i < n and depth > 0:
        c = masked[i]
        if c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _find_masked_template_end(masked: str, bt_pos: int) -> int:
    """Return index of the closing backtick for a template literal starting at ``bt_pos``."""
    n = len(masked)
    if bt_pos >= n or masked[bt_pos] != "`":
        return -1
    i = bt_pos + 1
    while i < n:
        c = masked[i]
        if c == "`":
            return i
        if c == "$" and i + 1 < n and masked[i + 1] == "{":
            close_b = _find_matching_delim(masked, i + 1, "{", "}")
            if close_b == -1:
                return -1
            i = close_b + 1
            continue
        i += 1
    return -1


def _extract_masked_template_interpolations(
    masked: str, bt_pos: int
) -> tuple[list[tuple[int, int]], int] | None:
    """Return ``([(expr_start, expr_end), ...], pos_after_backtick)`` using lexed ``masked``."""
    n = len(masked)
    if bt_pos >= n or masked[bt_pos] != "`":
        return None
    interps: list[tuple[int, int]] = []
    i = bt_pos + 1
    while i < n:
        c = masked[i]
        if c == "`":
            return interps, i + 1
        if c == "$" and i + 1 < n and masked[i + 1] == "{":
            close_b = _find_matching_delim(masked, i + 1, "{", "}")
            if close_b == -1:
                return None
            interps.append((i + 2, close_b))
            i = close_b + 1
            continue
        i += 1
    return None


def _trim_span(masked: str, start: int, end: int) -> tuple[int, int]:
    while start < end and masked[start].isspace():
        start += 1
    while end > start and masked[end - 1].isspace():
        end -= 1
    return start, end


def _strip_outer_parens(masked: str, start: int, end: int) -> tuple[int, int]:
    start, end = _trim_span(masked, start, end)
    while start < end and masked[start] == "(" and masked[end - 1] == ")":
        close = _find_matching_delim(masked, start, "(", ")")
        if close == end - 1:
            start, end = _trim_span(masked, start + 1, end - 1)
        else:
            break
    return start, end


def _extract_js_expr_end(
    masked: str, start: int, limit: int | None = None, *, stop_at_comma: bool = False
) -> int:
    """Find balanced end of a JS expression starting at ``start`` (handles multi-line & ASI)."""
    n = len(masked) if limit is None else min(len(masked), limit)
    i = start
    while i < n and masked[i].isspace():
        i += 1
    paren = 0
    bracket = 0
    brace = 0
    prev_non_ws = ""
    while i < n:
        ch = masked[i]
        if ch == "`":
            end_bt = _find_masked_template_end(masked, i)
            if end_bt == -1:
                return n
            i = end_bt + 1
            prev_non_ws = "`"
            continue
        if ch == "(":
            paren += 1
            prev_non_ws = "("
            i += 1
            continue
        if ch == ")":
            if paren == 0:
                return i
            paren -= 1
            prev_non_ws = ")"
            i += 1
            continue
        if ch == "[":
            bracket += 1
            prev_non_ws = "["
            i += 1
            continue
        if ch == "]":
            if bracket == 0:
                return i
            bracket -= 1
            prev_non_ws = "]"
            i += 1
            continue
        if ch == "{":
            brace += 1
            prev_non_ws = "{"
            i += 1
            continue
        if ch == "}":
            if brace == 0:
                return i
            brace -= 1
            prev_non_ws = "}"
            i += 1
            continue
        if paren == 0 and bracket == 0 and brace == 0:
            if ch == ";":
                return i
            if stop_at_comma and ch == ",":
                return i
            if ch == "\n":
                # ASI check: continue across newline only if previous token ends with an operator
                # or next non-whitespace token starts with a continuation operator.
                k = i + 1
                while k < n and masked[k].isspace():
                    k += 1
                next_ch = masked[k] if k < n else ""
                next_two = masked[k : k + 2] if k + 1 < n else next_ch
                continues = prev_non_ws in {
                    "+",
                    "-",
                    "*",
                    "/",
                    "%",
                    "?",
                    ":",
                    "&",
                    "|",
                    "=",
                    ",",
                    ".",
                    "!",
                    "~",
                    "<",
                    ">",
                    "=>",
                } or (
                    next_ch in {"?", ":", ".", "+", "(", "["}
                    or next_two in {"&&", "||", "??", "?."}
                )
                if not continues:
                    return i
                i += 1
                continue
        if not ch.isspace():
            if ch == "=" and i + 1 < n and masked[i + 1] == ">":
                prev_non_ws = "=>"
                i += 2
                continue
            prev_non_ws = ch
        i += 1
    return n


def _split_top_level_spans(masked: str, start: int, end: int, sep: str = ",") -> list[tuple[int, int]]:
    """Split ``masked[start:end]`` by ``sep`` at nesting depth 0."""
    spans: list[tuple[int, int]] = []
    cur = start
    i = start
    paren = bracket = brace = 0
    while i < end:
        ch = masked[i]
        if ch == "`":
            eb = _find_masked_template_end(masked, i)
            if eb == -1 or eb >= end:
                break
            i = eb + 1
            continue
        if ch == "(":
            paren += 1
        elif ch == ")":
            paren = max(0, paren - 1)
        elif ch == "[":
            bracket += 1
        elif ch == "]":
            bracket = max(0, bracket - 1)
        elif ch == "{":
            brace += 1
        elif ch == "}":
            brace = max(0, brace - 1)
        elif ch == sep and paren == 0 and bracket == 0 and brace == 0:
            s, e = _trim_span(masked, cur, i)
            if s < e:
                spans.append((s, e))
            cur = i + 1
        i += 1
    s, e = _trim_span(masked, cur, end)
    if s < e:
        spans.append((s, e))
    return spans


@dataclass(frozen=True, slots=True)
class _JsParamSlot:
    """Single positional JS parameter slot (simple, object/array destructured, or rest)."""

    kind: Literal["ident", "object", "array", "rest"]
    local_name: str = ""
    default_span: tuple[int, int] | None = None
    # For "object": tuple of (prop_key, local_name, default_span);
    # For "array": tuple of ("", local_name, default_span).
    fields: tuple[tuple[str, str, tuple[int, int] | None], ...] = ()
    has_rest: bool = False


def _param_slot_local_names(slots: Sequence[_JsParamSlot] | None) -> list[str]:
    """Return all local binding names introduced by ``slots``."""
    if not slots:
        return []
    out: list[str] = []
    for slot in slots:
        if slot.kind in ("ident", "rest"):
            if slot.local_name:
                out.append(slot.local_name)
        else:
            for _, local_name, _ in slot.fields:
                if local_name:
                    out.append(local_name)
    return out


@dataclass(slots=True)
class _JsFuncDef:
    """Parsed JS function, arrow function, or class method definition."""

    name: str
    params_raw: str
    body_start: int
    body_end: int
    is_expr_body: bool
    is_exported: bool = False
    is_method: bool = False
    file_name: str = ""
    owner_scope: _JsScope | None = None
    params_start: int = 0
    params_end: int = 0
    _return_spans: list[tuple[int, int]] | None = None
    _param_slots: list[_JsParamSlot] | None = None


_JS_SCOPE_UID = itertools.count(1)


@dataclass(slots=True)
class _JsScope:
    """Per-block, per-function, or module-level lexical binding table."""

    parent: _JsScope | None = None
    span_start: int = 0
    span_end: int = 0
    uid: int = field(default_factory=lambda: next(_JS_SCOPE_UID))
    children: list[_JsScope] = field(default_factory=list)
    nested_funcs: list[_JsFuncDef] = field(default_factory=list)
    var_exprs: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    tainted_vars: set[str] = field(default_factory=set)
    array_elem_exprs: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    # Destructured elements of an array-valued expression (`const [, , a, b] = expr`)
    array_destruct_src: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Indexed destructuring (`const [a, b, c] = localFn(...)`) -> (rhs_s, rhs_e, elem_idx)
    array_destruct_idx: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    # Properties destructured from `this._context` (`const { addressDetails } = this._context`)
    context_props: set[str] = field(default_factory=set)
    const_obj_exprs: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    # Nested static lookup tables: `{ k: { prop: "literal", ... } }` -> `prop -> [val_spans]`
    const_nested_obj_props: dict[str, dict[str, list[tuple[int, int]]]] = field(default_factory=dict)
    local_funcs: dict[str, _JsFuncDef] = field(default_factory=dict)
    safe_params: set[str] = field(default_factory=set)
    escaper_params: set[str] = field(default_factory=set)
    safe_fn_params: set[str] = field(default_factory=set)
    param_default_exprs: dict[str, tuple[int, int]] = field(default_factory=dict)


@dataclass(slots=True)
class _JsEvalMemo:
    """Per-audit memoization cache for JS expression/array/escaper safety checks."""

    expr_cache: dict[tuple[str, str, int, int, int, int], bool] = field(default_factory=dict)
    escaper_cache: dict[tuple[str, int], bool] = field(default_factory=dict)
    has_sibling_context: bool = False


@dataclass(slots=True)
class _JsFileModel:
    """Indexed JS module: lexed mask, functions/methods, imports, exports, and sink wrappers."""

    file_name: str
    raw: str
    masked: str
    line_comments: dict[int, list[str]]
    line_starts: list[int]
    top_scope: _JsScope
    funcs: dict[str, _JsFuncDef] = field(default_factory=dict)
    methods: dict[str, _JsFuncDef] = field(default_factory=dict)
    class_methods: list[tuple[int, int, dict[str, _JsFuncDef]]] = field(default_factory=list)
    exported_funcs: dict[str, _JsFuncDef] = field(default_factory=dict)
    exported_consts: set[str] = field(default_factory=set)
    reexports: dict[str, tuple[str, str]] = field(default_factory=dict)
    imports_named: dict[str, tuple[str, str]] = field(default_factory=dict)
    imports_ns: dict[str, str] = field(default_factory=dict)
    # Local/exported wrapper -> (param_index, exact sink_positions) where `<el>.innerHTML = <param>`
    local_sink_wrappers: dict[str, tuple[int, tuple[int, ...]]] = field(default_factory=dict)
    exported_sink_wrappers: dict[str, tuple[int, tuple[int, ...]]] = field(default_factory=dict)


def _extract_js_param_slots(
    raw: str, masked: str, params_raw: str, params_base: int
) -> list[_JsParamSlot]:
    """Parse JS positional parameter slots, preserving destructured object property keys."""
    slots: list[_JsParamSlot] = []
    p_len = len(params_raw)
    if not p_len:
        return slots
    for s, e in _split_top_level_spans(masked, params_base, params_base + p_len):
        seg_m = masked[s:e]
        seg_r = raw[s:e]
        if seg_m.startswith("..."):
            nm = seg_r[3:].strip()
            slots.append(_JsParamSlot(kind="rest", local_name=nm if _JS_IDENT_RE.match(nm) else ""))
            continue
        if seg_m.startswith("{"):
            close_b = _find_matching_delim(masked, s, "{", "}")
            fields: list[tuple[str, str, tuple[int, int] | None]] = []
            has_rest = False
            outer_def: tuple[int, int] | None = None
            if close_b != -1:
                outer_eq = _find_top_level_char(masked, close_b + 1, e, "=")
                if outer_eq != -1:
                    outer_def = _trim_span(masked, outer_eq + 1, e)
                for fs, fe in _split_top_level_spans(masked, s + 1, close_b):
                    if masked[fs:fe].startswith("..."):
                        has_rest = True
                        rnm = raw[fs + 3 : fe].strip()
                        if _JS_IDENT_RE.match(rnm):
                            fields.append(("", rnm, None))
                        continue
                    eq_pos = _find_top_level_char(masked, fs, fe, "=")
                    lhs_end = eq_pos if eq_pos != -1 else fe
                    colon_pos = _find_top_level_char(masked, fs, lhs_end, ":")
                    if colon_pos != -1:
                        key_m = masked[fs:colon_pos].strip()
                        prop_key = (
                            ""
                            if key_m.startswith("[")
                            else raw[fs:colon_pos].strip().strip("'\"")
                        )
                        local_txt = raw[colon_pos + 1 : lhs_end].strip()
                        local_m = masked[colon_pos + 1 : lhs_end].strip()
                    else:
                        prop_key = raw[fs:lhs_end].strip()
                        local_txt = prop_key
                        local_m = masked[fs:lhs_end].strip()
                    if _JS_IDENT_RE.match(local_txt):
                        default_span = (
                            _trim_span(masked, eq_pos + 1, fe) if eq_pos != -1 else None
                        )
                        fields.append((prop_key, local_txt, default_span))
                    else:
                        # Nested destructuring pattern: record all bound identifiers with empty key
                        # so they are conservatively shadowed/tainted.
                        for nested_nm in re.findall(r"\b[A-Za-z_$][A-Za-z0-9_$]*\b", local_m):
                            if nested_nm not in _JS_CONTROL_KEYWORDS:
                                fields.append(("", nested_nm, None))
            slots.append(
                _JsParamSlot(
                    kind="object",
                    default_span=outer_def,
                    fields=tuple(fields),
                    has_rest=has_rest,
                )
            )
            continue
        if seg_m.startswith("["):
            close_b = _find_matching_delim(masked, s, "[", "]")
            elems: list[tuple[str, str, tuple[int, int] | None]] = []
            has_rest = False
            outer_def = None
            if close_b != -1:
                outer_eq = _find_top_level_char(masked, close_b + 1, e, "=")
                if outer_eq != -1:
                    outer_def = _trim_span(masked, outer_eq + 1, e)
                for fs, fe in _split_top_level_spans(masked, s + 1, close_b):
                    if masked[fs:fe].startswith("..."):
                        has_rest = True
                        rnm = raw[fs + 3 : fe].strip()
                        if _JS_IDENT_RE.match(rnm):
                            elems.append(("", rnm, None))
                        continue
                    eq_pos = _find_top_level_char(masked, fs, fe, "=")
                    lhs_end = eq_pos if eq_pos != -1 else fe
                    lhs = raw[fs:lhs_end].strip()
                    if _JS_IDENT_RE.match(lhs):
                        default_span = (
                            _trim_span(masked, eq_pos + 1, fe) if eq_pos != -1 else None
                        )
                        elems.append(("", lhs, default_span))
                    else:
                        for nested_nm in re.findall(
                            r"\b[A-Za-z_$][A-Za-z0-9_$]*\b", masked[fs:lhs_end]
                        ):
                            if nested_nm not in _JS_CONTROL_KEYWORDS:
                                elems.append(("", nested_nm, None))
            slots.append(
                _JsParamSlot(
                    kind="array",
                    default_span=outer_def,
                    fields=tuple(elems),
                    has_rest=has_rest,
                )
            )
            continue
        eq_pos = _find_top_level_char(masked, s, e, "=")
        lhs = raw[s : (eq_pos if eq_pos != -1 else e)].strip()
        default_span = _trim_span(masked, eq_pos + 1, e) if eq_pos != -1 else None
        slots.append(
            _JsParamSlot(
                kind="ident",
                local_name=lhs if _JS_IDENT_RE.match(lhs) else "",
                default_span=default_span,
            )
        )
    return slots


def _find_top_level_char(masked: str, start: int, end: int, target: str) -> int:
    """Find first occurrence of single char ``target`` at depth 0 inside ``[start:end]``."""
    i = start
    paren = bracket = brace = 0
    while i < end:
        c = masked[i]
        if c == "`":
            eb = _find_masked_template_end(masked, i)
            if eb == -1 or eb >= end:
                break
            i = eb + 1
            continue
        if c == "(":
            paren += 1
        elif c == ")":
            paren = max(0, paren - 1)
        elif c == "[":
            bracket += 1
        elif c == "]":
            bracket = max(0, bracket - 1)
        elif c == "{":
            brace += 1
        elif c == "}":
            brace = max(0, brace - 1)
        elif c == target and paren == 0 and bracket == 0 and brace == 0:
            if target == "=" and (
                (i > start and masked[i - 1] in ("=", "!", "<", ">"))
                or (i + 1 < end and masked[i + 1] in ("=", ">"))
            ):
                i += 1
                continue
            return i
        i += 1
    return -1


def _extract_func_return_spans(masked: str, fn: _JsFuncDef) -> list[tuple[int, int]]:
    """Collect all top-level ``return <expr>`` spans of ``fn`` (skipping nested functions)."""
    if fn._return_spans is not None:
        return fn._return_spans
    if fn.is_expr_body:
        s, e = _strip_outer_parens(masked, fn.body_start, fn.body_end)
        fn._return_spans = [(s, e)] if s < e else []
        return fn._return_spans

    returns: list[tuple[int, int]] = []
    i = fn.body_start
    end = fn.body_end
    while i < end:
        ch = masked[i]
        if ch == "`":
            eb = _find_masked_template_end(masked, i)
            i = end if eb == -1 else eb + 1
            continue
        # Skip nested `function ... { ... }`
        if masked.startswith("function", i) and (i == fn.body_start or not (masked[i - 1].isalnum() or masked[i - 1] in ("_", "$"))):
            after = i + 8
            if after < end and not (masked[after].isalnum() or masked[after] in ("_", "$")):
                lp = masked.find("(", after, end)
                if lp != -1:
                    rp = _find_matching_delim(masked, lp, "(", ")")
                    if rp != -1:
                        lb = masked.find("{", rp + 1, end)
                        if lb != -1:
                            rb = _find_matching_delim(masked, lb, "{", "}")
                            if rb != -1:
                                i = rb + 1
                                continue
        # Skip nested arrow `=> { ... }` or `=> expr`
        if ch == "=" and i + 1 < end and masked[i + 1] == ">":
            j = i + 2
            while j < end and masked[j].isspace():
                j += 1
            if j < end and masked[j] == "{":
                rb = _find_matching_delim(masked, j, "{", "}")
                i = end if rb == -1 else rb + 1
                continue
            i = j
            continue
        # Match `return` keyword
        if (
            masked.startswith("return", i)
            and (i == fn.body_start or not (masked[i - 1].isalnum() or masked[i - 1] in ("_", "$", ".")))
            and (i + 6 >= end or not (masked[i + 6].isalnum() or masked[i + 6] in ("_", "$")))
        ):
            j = i + 6
            while j < end and masked[j] in (" ", "\t", "\r"):
                j += 1
            if j < end and masked[j] not in (";", "\n", "}"):
                expr_end = _extract_js_expr_end(masked, j, end)
                s, e = _trim_span(masked, j, expr_end)
                if s < e:
                    returns.append((s, e))
                i = expr_end
                continue
            i = j
            continue
        i += 1
    fn._return_spans = returns
    return returns


def _parse_arrow_or_func_expr(
    raw: str, masked: str, start: int, end: int, name: str, file_name: str, owner_scope: _JsScope | None
) -> _JsFuncDef | None:
    """If ``masked[start:end]`` is a function expression or arrow function, return ``_JsFuncDef``."""
    s, e = _strip_outer_parens(masked, start, end)
    if s >= e:
        return None
    i = s
    if masked.startswith("async", i) and i + 5 < e and masked[i + 5].isspace():
        i += 5
        while i < e and masked[i].isspace():
            i += 1
    # `function [name](params) { ... }`
    if masked.startswith("function", i) and (i + 8 >= e or not (masked[i + 8].isalnum() or masked[i + 8] in ("_", "$"))):
        lp = masked.find("(", i + 8, e)
        if lp == -1:
            return None
        rp = _find_matching_delim(masked, lp, "(", ")")
        if rp == -1 or rp >= e:
            return None
        lb = masked.find("{", rp + 1, e)
        if lb == -1 or lb >= e:
            return None
        rb = _find_matching_delim(masked, lb, "{", "}")
        if rb == -1 or rb > e:
            return None
        fn = _JsFuncDef(
            name=name,
            params_raw=raw[lp + 1 : rp],
            body_start=lb + 1,
            body_end=rb,
            is_expr_body=False,
            file_name=file_name,
            owner_scope=owner_scope,
            params_start=lp + 1,
            params_end=rp,
        )
        fn._param_slots = _extract_js_param_slots(raw, masked, fn.params_raw, lp + 1)
        return fn

    # Arrow `(params) => ...` or `ident => ...`
    params_start = -1
    params_end = -1
    arrow_pos = -1
    if masked[i] == "(":
        rp = _find_matching_delim(masked, i, "(", ")")
        if rp != -1 and rp < e:
            k = rp + 1
            while k < e and masked[k].isspace():
                k += 1
            if k + 1 < e and masked[k : k + 2] == "=>":
                params_start, params_end = i + 1, rp
                arrow_pos = k
    else:
        j = i
        while j < e and (masked[j].isalnum() or masked[j] in ("_", "$")):
            j += 1
        if j > i:
            k = j
            while k < e and masked[k].isspace():
                k += 1
            if k + 1 < e and masked[k : k + 2] == "=>":
                params_start, params_end = i, j
                arrow_pos = k

    if arrow_pos == -1:
        return None
    body_s = arrow_pos + 2
    while body_s < e and masked[body_s].isspace():
        body_s += 1
    if body_s >= e:
        return None
    if masked[body_s] == "{":
        rb = _find_matching_delim(masked, body_s, "{", "}")
        if rb == -1 or rb > e:
            return None
        fn = _JsFuncDef(
            name=name,
            params_raw=raw[params_start:params_end],
            body_start=body_s + 1,
            body_end=rb,
            is_expr_body=False,
            file_name=file_name,
            owner_scope=owner_scope,
            params_start=params_start,
            params_end=params_end,
        )
    else:
        fn = _JsFuncDef(
            name=name,
            params_raw=raw[params_start:params_end],
            body_start=body_s,
            body_end=e,
            is_expr_body=True,
            file_name=file_name,
            owner_scope=owner_scope,
            params_start=params_start,
            params_end=params_end,
        )
    fn._param_slots = _extract_js_param_slots(raw, masked, fn.params_raw, params_start)
    return fn


_JS_OUTER_MUT_RE: Final = re.compile(
    r"(?<![.\w$])([A-Za-z_$][\w$]*)\s*"
    r"(?:\.(?:push|unshift|splice)\s*\(|"
    r"\.[A-Za-z_$][\w$]*\s*(?:\+=|\|\|=|\?\?=|&&=|=(?![=>]))|"
    r"\[[^\]]*\]\s*(?:\+=|\|\|=|\?\?=|&&=|=(?![=>]))|"
    r"(?:\+=|\|\|=|\?\?=|&&=|=(?![=>])))"
)
_JS_OBJ_ASSIGN_RE: Final = re.compile(r"\bObject\.assign\s*\(\s*([A-Za-z_$][\w$]*)\b")


def _taint_scope_mutations_from_span(
    masked: str,
    start_scope: _JsScope,
    mutable_root: _JsScope,
    sub_start: int,
    sub_end: int,
    param_names: set[str] | None = None,
) -> None:
    """Conservatively taint bindings within ``[start_scope .. mutable_root]`` mutated inside ``[sub_start:sub_end]``.

    NEVER walks above ``mutable_root`` so cached ancestor scopes (like ``model.top_scope``) remain immutable.
    """
    sub_m = masked[sub_start:sub_end]
    shadowed: set[str] = set(param_names or ())
    for dm in re.finditer(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)", sub_m):
        shadowed.add(dm.group(1))
    for dm in re.finditer(r"\b(?:const|let|var)\s*[\{\[]([^\}\]]*)[\}\]]", sub_m):
        for nm in re.findall(r"\b[A-Za-z_$][\w$]*\b", dm.group(1)):
            if nm not in _JS_CONTROL_KEYWORDS:
                shadowed.add(nm)

    def _taint_name(nm: str) -> None:
        if nm in _JS_CONTROL_KEYWORDS or nm in shadowed:
            return
        cur_s: _JsScope | None = start_scope
        while cur_s is not None:
            if (
                nm in cur_s.var_exprs
                or nm in cur_s.array_elem_exprs
                or nm in cur_s.const_obj_exprs
                or nm in cur_s.const_nested_obj_props
                or nm in cur_s.local_funcs
            ):
                cur_s.tainted_vars.add(nm)
                break
            if cur_s is mutable_root:
                break
            cur_s = cur_s.parent

    for mm in _JS_OUTER_MUT_RE.finditer(sub_m):
        _taint_name(mm.group(1))
    for mm in _JS_OBJ_ASSIGN_RE.finditer(sub_m):
        _taint_name(mm.group(1))


def _build_js_scope(
    raw: str,
    masked: str,
    start: int,
    end: int,
    *,
    file_name: str,
    parent: _JsScope | None = None,
    mutable_root: _JsScope | None = None,
) -> _JsScope:
    """Scan statements in ``[start:end]`` into a block-scoped ``_JsScope`` tree (without mutating ancestors above ``mutable_root``)."""
    scope = _JsScope(parent=parent, span_start=start, span_end=end)
    eff_root = scope if mutable_root is None else mutable_root
    i = start

    def _find_mutable_binding_scope(vname: str) -> _JsScope | None:
        cur: _JsScope | None = scope
        while cur is not None:
            if (
                vname in cur.var_exprs
                or vname in cur.array_elem_exprs
                or vname in cur.const_obj_exprs
                or vname in cur.const_nested_obj_props
                or vname in cur.local_funcs
                or vname in cur.tainted_vars
            ):
                return cur
            if cur is eff_root:
                return None
            cur = cur.parent
        return None

    def _taint_outer_mutations(
        sub_start: int, sub_end: int, param_names: set[str] | None = None
    ) -> None:
        _taint_scope_mutations_from_span(masked, scope, eff_root, sub_start, sub_end, param_names)

    def _record_var(vname: str, rhs_s: int, rhs_e: int, *, is_decl: bool = True) -> None:
        rs, re_ = _trim_span(masked, rhs_s, rhs_e)
        if rs >= re_:
            return
        if is_decl:
            target = scope
        else:
            found_mut = _find_mutable_binding_scope(vname)
            if found_mut is None:
                # Reassigning a binding from an immutable ancestor/cached scope (or undeclared global):
                # shadow-taint locally without ever mutating cached parent scopes!
                scope.tainted_vars.add(vname)
                return
            target = found_mut
        if not is_decl:
            target.const_obj_exprs.pop(vname, None)
            target.const_nested_obj_props.pop(vname, None)
            if vname in target.local_funcs:
                del target.local_funcs[vname]
                target.tainted_vars.add(vname)
        # Arrow / function expression binding
        fn_def = _parse_arrow_or_func_expr(raw, masked, rs, re_, vname, file_name, target)
        if fn_def is not None:
            if is_decl:
                target.local_funcs[vname] = fn_def
            _taint_outer_mutations(
                fn_def.body_start,
                fn_def.body_end,
                set(_param_slot_local_names(fn_def._param_slots)),
            )
            return
        target.var_exprs.setdefault(vname, []).append((rs, re_))
        # Track literal array initializers `[e1, e2, ...]` (or `[...].filter(Boolean)`)
        s_unw, e_unw = _strip_outer_parens(masked, rs, re_)
        is_arr_lit = False
        if s_unw < e_unw and masked[s_unw] == "[":
            cb = _find_matching_delim(masked, s_unw, "[", "]")
            if cb != -1 and (
                cb == e_unw - 1
                or masked[cb + 1 : e_unw].strip().startswith((".filter(", ".slice(", ".reverse(", ".sort("))
            ):
                elems = _split_top_level_spans(masked, s_unw + 1, cb)
                target.array_elem_exprs.setdefault(vname, []).extend(elems)
                is_arr_lit = True
        if not is_decl and not is_arr_lit and vname in target.array_elem_exprs:
            target.tainted_vars.add(vname)
        # Track constant object lookup tables `{ k: v, ... }` and 1-level nested `{ k: { prop: v } }`
        if s_unw < e_unw and masked[s_unw] == "{" and masked[e_unw - 1] == "}":
            cb = _find_matching_delim(masked, s_unw, "{", "}")
            if cb == e_unw - 1:
                vals: list[tuple[int, int]] = []
                nested_props: dict[str, list[tuple[int, int]]] = defaultdict(list)
                ok_obj = True
                all_nested = True
                for ps, pe in _split_top_level_spans(masked, s_unw + 1, cb):
                    if masked[ps:pe].startswith("..."):
                        ok_obj = False
                        break
                    colon = _find_top_level_char(masked, ps, pe, ":")
                    if colon == -1:
                        ok_obj = False
                        break
                    vs, ve = _trim_span(masked, colon + 1, pe)
                    if vs >= ve:
                        continue
                    vals.append((vs, ve))
                    if masked[vs] == "{" and masked[ve - 1] == "}":
                        icb = _find_matching_delim(masked, vs, "{", "}")
                        if icb == ve - 1:
                            for ips, ipe in _split_top_level_spans(masked, vs + 1, icb):
                                ic = _find_top_level_char(masked, ips, ipe, ":")
                                if ic == -1:
                                    all_nested = False
                                    break
                                pk = raw[ips:ic].strip().strip("'\"")
                                pvs, pve = _trim_span(masked, ic + 1, ipe)
                                if pk and pvs < pve:
                                    nested_props[pk].append((pvs, pve))
                        else:
                            all_nested = False
                    else:
                        all_nested = False
                if ok_obj and vals and len(target.var_exprs.get(vname, ())) == 1:
                    target.const_obj_exprs[vname] = vals
                    if all_nested and nested_props:
                        target.const_nested_obj_props[vname] = dict(nested_props)

    while i < end:
        ch = masked[i]
        if ch.isspace() or ch == ";":
            i += 1
            continue
        if ch == "`":
            eb = _find_masked_template_end(masked, i)
            i = end if eb == -1 else eb + 1
            continue

        # 1. Nested `function name(...) { ... }` -> record local func and skip its body
        if (
            masked.startswith(("export ", "async ", "function ", "function("), i)
            and (i == start or not (masked[i - 1].isalnum() or masked[i - 1] in ("_", "$", ".")))
        ):
            j = i
            is_exp = False
            if masked.startswith("export", j) and j + 6 < end and masked[j + 6].isspace():
                is_exp = True
                j += 6
                while j < end and masked[j].isspace():
                    j += 1
            if masked.startswith("async", j) and j + 5 < end and masked[j + 5].isspace():
                j += 5
                while j < end and masked[j].isspace():
                    j += 1
            if masked.startswith("function", j) and (j + 8 < end and not (masked[j + 8].isalnum() or masked[j + 8] in ("_", "$"))):
                k = j + 8
                while k < end and masked[k].isspace():
                    k += 1
                nm_s = k
                while k < end and (masked[k].isalnum() or masked[k] in ("_", "$")):
                    k += 1
                fname = raw[nm_s:k]
                while k < end and masked[k].isspace():
                    k += 1
                if k < end and masked[k] == "(":
                    rp = _find_matching_delim(masked, k, "(", ")")
                    if rp != -1 and rp < end:
                        lb = masked.find("{", rp + 1, end)
                        if lb != -1 and lb < end:
                            rb = _find_matching_delim(masked, lb, "{", "}")
                            if rb != -1 and rb <= end:
                                if fname:
                                    fn = _JsFuncDef(
                                        name=fname,
                                        params_raw=raw[k + 1 : rp],
                                        body_start=lb + 1,
                                        body_end=rb,
                                        is_expr_body=False,
                                        is_exported=is_exp,
                                        file_name=file_name,
                                        owner_scope=scope,
                                        params_start=k + 1,
                                        params_end=rp,
                                    )
                                    fn._param_slots = _extract_js_param_slots(raw, masked, fn.params_raw, k + 1)
                                    scope.local_funcs[fname] = fn
                                    _taint_outer_mutations(
                                        lb + 1, rb, set(_param_slot_local_names(fn._param_slots))
                                    )
                                else:
                                    anon_fn = _JsFuncDef(
                                        name="<anon_fn>",
                                        params_raw=raw[k + 1 : rp],
                                        body_start=lb + 1,
                                        body_end=rb,
                                        is_expr_body=False,
                                        file_name=file_name,
                                        owner_scope=scope,
                                        params_start=k + 1,
                                        params_end=rp,
                                    )
                                    anon_fn._param_slots = _extract_js_param_slots(
                                        raw, masked, anon_fn.params_raw, k + 1
                                    )
                                    scope.nested_funcs.append(anon_fn)
                                    _taint_outer_mutations(
                                        lb + 1, rb, set(_param_slot_local_names(anon_fn._param_slots))
                                    )
                                i = rb + 1
                                continue

        # 2. Skip `class ... { ... }` bodies when scanning outer/top scope
        if (
            masked.startswith("class", i)
            and (i == start or not (masked[i - 1].isalnum() or masked[i - 1] in ("_", "$", ".")))
            and (i + 5 < end and not (masked[i + 5].isalnum() or masked[i + 5] in ("_", "$")))
        ):
            lb = masked.find("{", i + 5, end)
            if lb != -1 and lb < end:
                rb = _find_matching_delim(masked, lb, "{", "}")
                if rb != -1 and rb <= end:
                    i = rb + 1
                    continue

        # 3. `for (const [a, b] of [[x1, y1], [x2, y2]])` destructuring loop
        if (
            masked.startswith("for", i)
            and (i == start or not (masked[i - 1].isalnum() or masked[i - 1] in ("_", "$", ".")))
            and (i + 3 < end and not (masked[i + 3].isalnum() or masked[i + 3] in ("_", "$")))
        ):
            lp = masked.find("(", i + 3, end)
            if lp != -1 and lp < end:
                rp = _find_matching_delim(masked, lp, "(", ")")
                if rp != -1 and rp < end:
                    header_m = masked[lp + 1 : rp]
                    of_m = re.search(r"\bof\b", header_m)
                    loop_bindings: dict[str, list[tuple[int, int]]] = {}
                    if of_m is not None:
                        lhs_m = header_m[: of_m.start()].strip()
                        rhs_s = lp + 1 + of_m.end()
                        rhs_e = rp
                        rs, re_ = _strip_outer_parens(masked, rhs_s, rhs_e)
                        if lhs_m.startswith(("const ", "let ", "var ")):
                            lhs_body = lhs_m.split(None, 1)[1].strip()
                            if lhs_body.startswith("[") and lhs_body.endswith("]") and rs < re_ and masked[rs] == "[":
                                cb = _find_matching_delim(masked, rs, "[", "]")
                                if cb == re_ - 1:
                                    names = [p.strip() for p in lhs_body[1:-1].split(",")]
                                    rows = _split_top_level_spans(masked, rs + 1, cb)
                                    for row_s, row_e in rows:
                                        if masked[row_s] == "[" and masked[row_e - 1] == "]":
                                            row_elems = _split_top_level_spans(masked, row_s + 1, row_e - 1)
                                            for idx_n, nm in enumerate(names):
                                                if _JS_IDENT_RE.match(nm) and idx_n < len(row_elems):
                                                    loop_bindings.setdefault(nm, []).append(row_elems[idx_n])
                    # Attach loop bindings to a child scope covering the loop body (block or single statement)
                    body_k = rp + 1
                    while body_k < end and masked[body_k].isspace():
                        body_k += 1
                    if body_k < end and masked[body_k] == "{":
                        rb = _find_matching_delim(masked, body_k, "{", "}")
                        if rb != -1 and rb <= end:
                            child = _build_js_scope(
                                raw, masked, body_k + 1, rb, file_name=file_name, parent=scope, mutable_root=eff_root
                            )
                            for nm, spans in loop_bindings.items():
                                child.var_exprs.setdefault(nm, []).extend(spans)
                            scope.children.append(child)
                            i = rb + 1
                            continue
                    if loop_bindings:
                        stmt_end = _extract_js_expr_end(masked, body_k, end)
                        child = _build_js_scope(
                            raw, masked, body_k, stmt_end, file_name=file_name, parent=scope, mutable_root=eff_root
                        )
                        for nm, spans in loop_bindings.items():
                            child.var_exprs.setdefault(nm, []).extend(spans)
                        scope.children.append(child)
                        i = max(rp + 1, stmt_end)
                        continue
                    i = rp + 1
                    continue

        # 4. Declarations: `const|let|var ...` (supports comma-separated declarators & array destructuring)
        decl_kw: str | None = None
        for kw in ("const", "let", "var"):
            klen = len(kw)
            if (
                masked.startswith(kw, i)
                and (i == start or not (masked[i - 1].isalnum() or masked[i - 1] in ("_", "$", ".")))
                and i + klen < end
                and masked[i + klen].isspace()
            ):
                decl_kw = kw
                break
        if decl_kw is not None:
            j = i + len(decl_kw)
            while j < end:
                while j < end and masked[j].isspace():
                    j += 1
                if j >= end or masked[j] in (";", "}"):
                    break
                # Array destructuring `const [a, b] = ...`
                if masked[j] == "[":
                    cb = _find_matching_delim(masked, j, "[", "]")
                    if cb == -1 or cb >= end:
                        break
                    k = cb + 1
                    while k < end and masked[k].isspace():
                        k += 1
                    if k < end and masked[k] == "=" and (k + 1 >= end or masked[k + 1] != "="):
                        rhs_end = _extract_js_expr_end(masked, k + 1, end, stop_at_comma=True)
                        rs, re_ = _strip_outer_parens(masked, k + 1, rhs_end)
                        dnames = [raw[ns:ne].strip() for ns, ne in _split_top_level_spans(masked, j + 1, cb)]
                        if rs < re_ and masked[rs] == "[" and masked[re_ - 1] == "]":
                            elems = _split_top_level_spans(masked, rs + 1, re_ - 1)
                            for idx_n, dnm in enumerate(dnames):
                                if _JS_IDENT_RE.match(dnm) and idx_n < len(elems):
                                    _record_var(dnm, elems[idx_n][0], elems[idx_n][1])
                        else:
                            # Preserve RHS span + element index so tuple-returning calls evaluate
                            # inside the callee's own lexical scope (no parameter/outer-scope leak!).
                            for idx_n, dnm in enumerate(dnames):
                                if _JS_IDENT_RE.match(dnm):
                                    scope.array_destruct_src[dnm] = (rs, re_)
                                    scope.array_destruct_idx[dnm] = (rs, re_, idx_n)
                        j = rhs_end
                        if j < end and masked[j] == ",":
                            j += 1
                            continue
                        break
                    break
                # Object destructuring `const { a, b } = ...` -> track `this._context` props, skip past RHS
                if masked[j] == "{":
                    cb = _find_matching_delim(masked, j, "{", "}")
                    if cb == -1 or cb >= end:
                        break
                    k = cb + 1
                    while k < end and masked[k].isspace():
                        k += 1
                    if k < end and masked[k] == "=" and (k + 1 >= end or masked[k + 1] != "="):
                        rhs_end = _extract_js_expr_end(masked, k + 1, end, stop_at_comma=True)
                        rhs_str = raw[k + 1 : rhs_end].strip()
                        if rhs_str == "this._context":
                            for ps, pe in _split_top_level_spans(masked, j + 1, cb):
                                prop_txt = raw[ps:pe].strip().split("=")[0].strip()
                                if ":" in prop_txt:
                                    prop_txt = prop_txt.split(":", 1)[1].strip()
                                if _JS_IDENT_RE.match(prop_txt):
                                    scope.context_props.add(prop_txt)
                        j = rhs_end
                        if j < end and masked[j] == ",":
                            j += 1
                            continue
                        break
                    break
                # Simple identifier declarator `name [= rhs]`
                nm_s = j
                while j < end and (masked[j].isalnum() or masked[j] in ("_", "$")):
                    j += 1
                vname = raw[nm_s:j]
                if not vname:
                    break
                while j < end and masked[j].isspace():
                    j += 1
                if j < end and masked[j] == "=" and (j + 1 >= end or masked[j + 1] not in ("=", ">")):
                    rhs_end = _extract_js_expr_end(masked, j + 1, end, stop_at_comma=True)
                    _record_var(vname, j + 1, rhs_end, is_decl=True)
                    j = rhs_end
                else:
                    # Uninitialized declaration like `let body;` -> reserve slot in this scope
                    scope.var_exprs.setdefault(vname, [])
                if j < end and masked[j] == ",":
                    j += 1
                    continue
                break
            i = max(i + 1, j)
            continue

        # 5. Track `arr.push(...)` / `arr.unshift(...)` and bare reassignments `name = expr` / `name += expr`
        if ch.isalpha() or ch in ("_", "$"):
            prev_ch = masked[i - 1] if i > start else ""
            j = i + 1
            while j < end and (masked[j].isalnum() or masked[j] in ("_", "$")):
                j += 1
            ident = raw[i:j]
            if prev_ch != "." and ident not in _JS_CONTROL_KEYWORDS:
                k = j
                while k < end and masked[k].isspace():
                    k += 1
                # `Object.assign(target, ...)` mutates `target`
                if ident == "Object" and masked.startswith(".assign(", j):
                    lp = masked.find("(", j, end)
                    rp = _find_matching_delim(masked, lp, "(", ")")
                    if rp != -1 and rp < end:
                        oa_args = _split_top_level_spans(masked, lp + 1, rp)
                        if oa_args:
                            t_nm = raw[oa_args[0][0] : oa_args[0][1]].strip()
                            if _JS_IDENT_RE.match(t_nm):
                                oa_owner = _find_mutable_binding_scope(t_nm)
                                (oa_owner if oa_owner is not None else scope).tainted_vars.add(t_nm)
                        i = rp + 1
                        continue
                # `obj.prop = ...` / `obj.prop += ...` mutates `obj`
                if j < end and masked[j] == ".":
                    pk = j + 1
                    while pk < end and (masked[pk].isalnum() or masked[pk] in ("_", "$")):
                        pk += 1
                    if pk > j + 1:
                        eq_p = pk
                        while eq_p < end and masked[eq_p].isspace():
                            eq_p += 1
                        if (
                            eq_p < end
                            and masked[eq_p] == "="
                            and (eq_p + 1 >= end or masked[eq_p + 1] not in ("=", ">"))
                        ) or (
                            eq_p + 1 < end
                            and masked[eq_p : eq_p + 2] == "+="
                            and (eq_p + 2 >= end or masked[eq_p + 2] != "=")
                        ) or (
                            eq_p + 2 < end
                            and masked[eq_p : eq_p + 3] in ("||=", "??=", "&&=")
                        ):
                            p_owner = _find_mutable_binding_scope(ident)
                            (p_owner if p_owner is not None else scope).tainted_vars.add(ident)
                # `arr.push(...)` / `arr.unshift(...)` / `arr.splice(...)` / `arr[idx] = ...`
                if masked.startswith((".push(", ".unshift("), j):
                    lp = masked.find("(", j, end)
                    rp = _find_matching_delim(masked, lp, "(", ")")
                    if rp != -1 and rp < end:
                        push_args = _split_top_level_spans(masked, lp + 1, rp)
                        arr_owner = _find_mutable_binding_scope(ident)
                        if arr_owner is not None and ident in arr_owner.array_elem_exprs:
                            arr_owner.array_elem_exprs[ident].extend(push_args)
                        elif push_args:
                            (arr_owner if arr_owner is not None else scope).tainted_vars.add(ident)
                        i = rp + 1
                        continue
                if masked.startswith(".splice(", j):
                    lp = masked.find("(", j, end)
                    rp = _find_matching_delim(masked, lp, "(", ")")
                    if rp != -1 and rp < end:
                        sp_args = _split_top_level_spans(masked, lp + 1, rp)
                        has_spread = any(masked[as_:ae].startswith("...") for as_, ae in sp_args)
                        arr_owner = _find_mutable_binding_scope(ident)
                        if arr_owner is not None and ident in arr_owner.array_elem_exprs and not has_spread:
                            arr_owner.array_elem_exprs[ident].extend(sp_args[2:])
                        elif has_spread or len(sp_args) > 2:
                            (arr_owner if arr_owner is not None else scope).tainted_vars.add(ident)
                        i = rp + 1
                        continue
                if k < end and masked[k] == "[":
                    rb_idx = _find_matching_delim(masked, k, "[", "]")
                    if rb_idx != -1 and rb_idx < end:
                        eq_k = rb_idx + 1
                        while eq_k < end and masked[eq_k].isspace():
                            eq_k += 1
                        if eq_k < end and masked[eq_k] == "=" and (eq_k + 1 >= end or masked[eq_k + 1] not in ("=", ">")):
                            rhs_end = _extract_js_expr_end(masked, eq_k + 1, end, stop_at_comma=True)
                            arr_owner = _find_mutable_binding_scope(ident)
                            if arr_owner is not None and ident in arr_owner.array_elem_exprs:
                                arr_owner.array_elem_exprs[ident].append(_trim_span(masked, eq_k + 1, rhs_end))
                            else:
                                (arr_owner if arr_owner is not None else scope).tainted_vars.add(ident)
                            i = rhs_end
                            continue
                # Bare assignment `ident = expr` or `ident += / ||= / ??= / &&= expr`
                op_len = 0
                if k < end and masked[k] == "=" and (k + 1 >= end or masked[k + 1] not in ("=", ">")):
                    op_len = 1
                elif k + 1 < end and masked[k : k + 2] == "+=" and (k + 2 >= end or masked[k + 2] != "="):
                    op_len = 2
                elif k + 2 < end and masked[k : k + 3] in ("||=", "??=", "&&="):
                    op_len = 3
                if op_len > 0:
                    rhs_end = _extract_js_expr_end(masked, k + op_len, end, stop_at_comma=True)
                    if op_len >= 2:
                        # Compound assignment depends on prior value of `ident`: only keep tracking
                        # if `ident` is declared in our mutable scope chain; otherwise shadow-taint.
                        owner = _find_mutable_binding_scope(ident)
                        if owner is None or ident not in owner.var_exprs:
                            (owner if owner is not None else scope).tainted_vars.add(ident)
                        else:
                            _record_var(ident, k + op_len, rhs_end, is_decl=False)
                    else:
                        _record_var(ident, k + op_len, rhs_end, is_decl=False)
                    i = rhs_end
                    continue
            i = j
            continue

        # Scan & record arrow bodies inside expression statements (e.g. `addEventListener`, `.forEach`)
        if ch == "=" and i + 1 < end and masked[i + 1] == ">":
            # Recover arrow parameter span just before `=>`
            p_end = i - 1
            while p_end >= start and masked[p_end].isspace():
                p_end -= 1
            ap_s, ap_e = -1, -1
            if p_end >= start and masked[p_end] == ")":
                # Walk backwards to matching `(`
                pd = 1
                q = p_end - 1
                while q >= start and pd > 0:
                    if masked[q] == ")":
                        pd += 1
                    elif masked[q] == "(":
                        pd -= 1
                        if pd == 0:
                            ap_s, ap_e = q + 1, p_end
                            break
                    q -= 1
            elif p_end >= start and (masked[p_end].isalnum() or masked[p_end] in ("_", "$")):
                q = p_end
                while q >= start and (masked[q].isalnum() or masked[q] in ("_", "$")):
                    q -= 1
                ap_s, ap_e = q + 1, p_end + 1
            arrow_slots = (
                _extract_js_param_slots(raw, masked, raw[ap_s:ap_e], ap_s)
                if ap_s != -1 and ap_e >= ap_s
                else []
            )
            arrow_pnames = set(_param_slot_local_names(arrow_slots))

            j = i + 2
            while j < end and masked[j].isspace():
                j += 1
            if j < end and masked[j] == "{":
                rb = _find_matching_delim(masked, j, "{", "}")
                if rb != -1 and rb <= end:
                    arrow_fn = _JsFuncDef(
                        name="<arrow>",
                        params_raw=raw[ap_s:ap_e] if ap_s != -1 else "",
                        body_start=j + 1,
                        body_end=rb,
                        is_expr_body=False,
                        file_name=file_name,
                        owner_scope=scope,
                        params_start=max(0, ap_s),
                        params_end=max(0, ap_e),
                    )
                    arrow_fn._param_slots = arrow_slots
                    scope.nested_funcs.append(arrow_fn)
                    _taint_outer_mutations(j + 1, rb, arrow_pnames)
                i = end if rb == -1 else rb + 1
                continue
            expr_e = _extract_js_expr_end(masked, j, end, stop_at_comma=True)
            if expr_e > j:
                arrow_fn = _JsFuncDef(
                    name="<arrow>",
                    params_raw=raw[ap_s:ap_e] if ap_s != -1 else "",
                    body_start=j,
                    body_end=expr_e,
                    is_expr_body=True,
                    file_name=file_name,
                    owner_scope=scope,
                    params_start=max(0, ap_s),
                    params_end=max(0, ap_e),
                )
                arrow_fn._param_slots = arrow_slots
                scope.nested_funcs.append(arrow_fn)
                _taint_outer_mutations(j, expr_e, arrow_pnames)
                i = expr_e
                continue

        # Child `{ ... }` statement blocks get their own block scope (isolating `const`/`let`!)
        if ch == "{":
            rb = _find_matching_delim(masked, i, "{", "}")
            if rb != -1 and rb <= end:
                # Only treat as statement block if not an object literal after `=`, `(`, `[`, `,`, `:`, `?`, `return`
                prev_k = i - 1
                while prev_k >= start and masked[prev_k].isspace():
                    prev_k -= 1
                prev_c = masked[prev_k] if prev_k >= start else ""
                if prev_c in ("", ";", "{", "}", ")") or (
                    prev_c.isalpha()
                    and any(
                        masked[max(start, prev_k - len(kw) + 1) : prev_k + 1] == kw
                        for kw in ("else", "try", "finally", "do")
                    )
                ):
                    child = _build_js_scope(
                        raw, masked, i + 1, rb, file_name=file_name, parent=scope, mutable_root=eff_root
                    )
                    scope.children.append(child)
                    i = rb + 1
                    continue
        i += 1

    return scope


def _parse_js_imports(raw: str, masked: str) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    """Extract same-directory static & dynamic ES module imports."""
    imports_named: dict[str, tuple[str, str]] = {}
    imports_ns: dict[str, str] = {}

    def _basename(spec: str) -> str:
        clean = spec.strip().strip("'\"").split("?", 1)[0]
        return clean.rsplit("/", 1)[-1]

    # 1. Static ES imports (matched against lexed `masked` so comments/strings never hijack imports)
    for m in re.finditer(r"\bimport\s*\{([^}]*)\}\s*from\s*(?:\"[^\"]*\"|'[^']*')", masked):
        spec_m = re.search(r"from\s*['\"]([^'\"]+)['\"]", raw[m.start() : m.end()])
        if spec_m is None:
            continue
        fname = _basename(spec_m.group(1))
        for part in raw[m.start(1) : m.end(1)].split(","):
            part = part.strip()
            if not part:
                continue
            if " as " in part:
                orig, alias = (x.strip() for x in part.split(" as ", 1))
                if _JS_IDENT_RE.match(orig) and _JS_IDENT_RE.match(alias):
                    imports_named[alias] = (fname, orig)
            elif _JS_IDENT_RE.match(part):
                imports_named[part] = (fname, part)
    for m in re.finditer(
        r"\bimport\s*\*\s*as\s+([A-Za-z_$][\w$]*)\s+from\s*(?:\"[^\"]*\"|'[^']*')",
        masked,
    ):
        spec_m = re.search(r"from\s*['\"]([^'\"]+)['\"]", raw[m.start() : m.end()])
        if spec_m is not None:
            imports_ns[m.group(1)] = _basename(spec_m.group(1))

    # 2. Map `const urlVar = new URL("foo.js", import.meta.url)` (matched against `masked`)
    url_vars: dict[str, str] = {}
    for m in re.finditer(
        r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*new\s+URL\s*\(\s*(?:\"[^\"]*\"|'[^']*')",
        masked,
    ):
        lit_m = re.search(r"['\"]([^'\"]+\.js)['\"]", raw[m.start() : m.end()])
        if lit_m is not None:
            url_vars[m.group(1)] = _basename(lit_m.group(1))

    def _bind_import_target(lhs: str, fname: str) -> None:
        lhs = lhs.strip()
        if lhs.startswith("{") and lhs.endswith("}"):
            for part in lhs[1:-1].split(","):
                part = part.strip()
                if not part:
                    continue
                if ":" in part:
                    orig, alias = (x.strip() for x in part.split(":", 1))
                    if _JS_IDENT_RE.match(orig) and _JS_IDENT_RE.match(alias):
                        imports_named[alias] = (fname, orig)
                elif _JS_IDENT_RE.match(part):
                    imports_named[part] = (fname, part)
        elif _JS_IDENT_RE.match(lhs):
            imports_ns[lhs] = fname

    # 3. Single `const { ... } = await import(url.href)` / `const ns = await import(asset("foo.js"))`
    for m in re.finditer(
        r"\b(?:const|let|var)\s+(\{[^}]*\}|[A-Za-z_$][\w$]*)\s*=\s*await\s+import\s*\(",
        masked,
    ):
        lp = m.end() - 1
        rp = _find_matching_delim(masked, lp, "(", ")")
        if rp == -1:
            continue
        arg = raw[lp + 1 : rp].strip()
        lhs_txt = raw[m.start(1) : m.end(1)]
        m_lit = re.search(r"['\"]([^'\"]+\.js)['\"]", arg)
        if m_lit is not None:
            _bind_import_target(lhs_txt, _basename(m_lit.group(1)))
        else:
            m_uv = re.match(r"^([A-Za-z_$][\w$]*)\.href$", arg)
            if m_uv is not None and m_uv.group(1) in url_vars:
                _bind_import_target(lhs_txt, url_vars[m_uv.group(1)])

    # 4. Array destructured `const [a, { b: c }, ...] = await Promise.all([import(...), ...])`
    #    and `const [a, { b }, ...] = ["file1.js", "file2.js", ...].map(...)`
    for m in re.finditer(r"\b(?:const|let|var)\s*\[", masked):
        lb = m.end() - 1
        rb = _find_matching_delim(masked, lb, "[", "]")
        if rb == -1:
            continue
        k = rb + 1
        while k < len(masked) and masked[k].isspace():
            k += 1
        if k >= len(masked) or masked[k] != "=":
            continue
        rhs_end = _extract_js_expr_end(masked, k + 1)
        rhs_raw = raw[k + 1 : rhs_end]
        if "import(" not in rhs_raw and ".js" not in rhs_raw:
            continue
        lhs_spans = _split_top_level_spans(masked, lb + 1, rb)
        # Extract ordered `.js` filenames from rhs_raw
        fnames: list[str] = []
        for mf in re.finditer(r"['\"]([^'\"]+\.js)['\"]", rhs_raw):
            fnames.append(_basename(mf.group(1)))
        if len(fnames) == len(lhs_spans):
            for (ls, le), fn in zip(lhs_spans, fnames, strict=True):
                _bind_import_target(raw[ls:le], fn)

    # 5. Destructuring from imported namespace: `const { rich, inline, names } = text;`
    for m in re.finditer(
        r"\b(?:const|let|var)\s*(\{[^}]*\})\s*=\s*([A-Za-z_$][\w$]*)\s*(?:;|\n)",
        masked,
    ):
        ns_name = m.group(2)
        if ns_name in imports_ns:
            _bind_import_target(raw[m.start(1) : m.end(1)], imports_ns[ns_name])

    return imports_named, imports_ns


def _extract_class_methods(
    raw: str, masked: str, file_name: str, top_scope: _JsScope
) -> tuple[dict[str, _JsFuncDef], list[tuple[int, int, dict[str, _JsFuncDef]]]]:
    """Extract all class method definitions in ``masked``, grouped by class span."""
    methods: dict[str, _JsFuncDef] = {}
    class_groups: list[tuple[int, int, dict[str, _JsFuncDef]]] = []
    n = len(masked)
    i = 0
    while i < n:
        if (
            masked.startswith("class", i)
            and (i == 0 or not (masked[i - 1].isalnum() or masked[i - 1] in ("_", "$", ".")))
            and i + 5 < n
            and not (masked[i + 5].isalnum() or masked[i + 5] in ("_", "$"))
        ):
            lb = masked.find("{", i + 5)
            if lb == -1:
                break
            rb = _find_matching_delim(masked, lb, "{", "}")
            if rb == -1:
                break
            cls_map: dict[str, _JsFuncDef] = {}
            j = lb + 1
            while j < rb:
                if masked[j].isspace() or masked[j] == ";":
                    j += 1
                    continue
                # Optional modifiers: static / async / get / set
                k = j
                while True:
                    matched_mod = False
                    for mod in ("static", "async", "get", "set"):
                        ml = len(mod)
                        if (
                            masked.startswith(mod, k)
                            and k + ml < rb
                            and masked[k + ml].isspace()
                        ):
                            k += ml
                            while k < rb and masked[k].isspace():
                                k += 1
                            matched_mod = True
                    if not matched_mod:
                        break
                nm_s = k
                if k < rb and masked[k] == "#":
                    k += 1
                while k < rb and (masked[k].isalnum() or masked[k] in ("_", "$")):
                    k += 1
                mname = raw[nm_s:k]
                while k < rb and masked[k].isspace():
                    k += 1
                if mname and mname not in _JS_CONTROL_KEYWORDS and k < rb and masked[k] == "(":
                    rp = _find_matching_delim(masked, k, "(", ")")
                    if rp != -1 and rp < rb:
                        b_start = rp + 1
                        while b_start < rb and masked[b_start].isspace():
                            b_start += 1
                        if b_start < rb and masked[b_start] == "{":
                            b_end = _find_matching_delim(masked, b_start, "{", "}")
                            if b_end != -1 and b_end <= rb:
                                fn = _JsFuncDef(
                                    name=mname,
                                    params_raw=raw[k + 1 : rp],
                                    body_start=b_start + 1,
                                    body_end=b_end,
                                    is_expr_body=False,
                                    is_method=True,
                                    file_name=file_name,
                                    owner_scope=top_scope,
                                    params_start=k + 1,
                                    params_end=rp,
                                )
                                fn._param_slots = _extract_js_param_slots(raw, masked, fn.params_raw, k + 1)
                                cls_map[mname] = fn
                                methods[mname] = fn
                                j = b_end + 1
                                continue
                # Arrow or function-expression class field (`render = (el, raw) => { ... }`)
                if (
                    mname
                    and mname not in _JS_CONTROL_KEYWORDS
                    and k < rb
                    and masked[k] == "="
                    and (k + 1 >= rb or masked[k + 1] not in ("=", ">"))
                ):
                    rhs_end = _extract_js_expr_end(masked, k + 1, rb)
                    field_fn = _parse_arrow_or_func_expr(
                        raw, masked, k + 1, rhs_end, mname, file_name, top_scope
                    )
                    if field_fn is not None:
                        field_fn.is_method = True
                        cls_map[mname] = field_fn
                        methods[mname] = field_fn
                    j = max(j + 1, rhs_end + 1)
                    continue
                # Class field or unrecognized token: advance past statement
                nxt_end = _extract_js_expr_end(masked, j, rb)
                j = max(j + 1, nxt_end + 1)
            class_groups.append((lb, rb, cls_map))
            i = rb + 1
            continue
        i += 1
    return methods, class_groups


def _detect_sink_wrappers(model: _JsFileModel) -> None:
    """Detect functions/methods whose body assigns ``<el>.innerHTML = <param_k>`` directly.

    Records ONLY exact ``sink_pos`` offsets (never whole function bodies!) and uses true
    positional slot indices (so destructured params before ``html`` never shift ``p_idx``).
    """
    inner_assign_re = re.compile(
        r"\.(?:innerHTML|outerHTML)\s*(?<![=!<>])(?:\+=|\|\|=|\?\?=|&&=|=(?!=))\s*([A-Za-z_$][\w$]*)\s*(?:;|\n|\}|,)"
    )

    def _inspect_fn(fn: _JsFuncDef, is_method: bool) -> None:
        if not fn._param_slots or fn.is_expr_body:
            return
        simple_param_pos: dict[str, int] = {
            slot.local_name: slot_idx
            for slot_idx, slot in enumerate(fn._param_slots)
            if slot.kind == "ident" and slot.local_name
        }
        if not simple_param_pos:
            return
        body_m = model.masked[fn.body_start : fn.body_end]
        matches_by_idx: dict[int, list[int]] = defaultdict(list)
        for m in inner_assign_re.finditer(body_m):
            rhs_var = m.group(1)
            if rhs_var in simple_param_pos:
                p_idx = simple_param_pos[rhs_var]
                sink_pos = fn.body_start + m.start()
                if fn.is_exported and not is_method:
                    matches_by_idx[p_idx].append(sink_pos)
                elif is_method and (
                    fn.name == "_showBanner"
                    or (fn.name.startswith("_") and rhs_var in {"html", "markup"})
                ):
                    matches_by_idx[p_idx].append(sink_pos)
        for p_idx, positions in matches_by_idx.items():
            if fn.is_exported and not is_method:
                model.exported_sink_wrappers[fn.name] = (p_idx, tuple(positions))
            elif is_method and re.search(rf"\bthis\.{re.escape(fn.name)}(?:\?\.)?\s*\(", model.masked):
                model.local_sink_wrappers[fn.name] = (p_idx, tuple(positions))

    for fn in model.funcs.values():
        _inspect_fn(fn, is_method=False)
    for _, _, cls_map in model.class_methods:
        for fn in cls_map.values():
            _inspect_fn(fn, is_method=True)


def _build_js_file_model(file_name: str, raw: str) -> _JsFileModel:
    masked, line_comments, line_starts = _lex_js(raw)
    top_scope = _build_js_scope(raw, masked, 0, len(masked), file_name=file_name, parent=None)
    methods, class_methods = _extract_class_methods(raw, masked, file_name, top_scope)
    # Deterministically taint any module-level bindings mutated inside class method bodies
    # at model-build time (so cached `model.top_scope` is immutable thereafter!).
    for _, _, cls_map in class_methods:
        for m_fn in cls_map.values():
            _taint_scope_mutations_from_span(
                masked,
                top_scope,
                top_scope,
                m_fn.body_start,
                m_fn.body_end,
                set(_param_slot_local_names(m_fn._param_slots)),
            )
    imports_named, imports_ns = _parse_js_imports(raw, masked)

    exported_funcs: dict[str, _JsFuncDef] = {}
    exported_consts: set[str] = set()
    reexports: dict[str, tuple[str, str]] = {}
    for fname, fn in top_scope.local_funcs.items():
        if fn.is_exported:
            exported_funcs[fname] = fn
    # Also mark `export const fn = ...`, `export { a, b }`, and `export { a as b } from "./sib.js"` (on `masked`!)
    for m in re.finditer(r"\bexport\s+(?:const|let|var)\s+([A-Za-z_$][\w$]*)", masked):
        nm = m.group(1)
        if nm in top_scope.local_funcs:
            top_scope.local_funcs[nm].is_exported = True
            exported_funcs[nm] = top_scope.local_funcs[nm]
        else:
            exported_consts.add(nm)
    for m in re.finditer(
        r"\bexport\s*\{([^}]*)\}(?:\s*from\s*(?:\"[^\"]*\"|'[^']*'))?",
        masked,
    ):
        from_m = re.search(r"from\s*['\"]([^'\"]+)['\"]", raw[m.start() : m.end()])
        from_file = (
            from_m.group(1).strip().split("?", 1)[0].rsplit("/", 1)[-1]
            if from_m is not None
            else None
        )
        for part in raw[m.start(1) : m.end(1)].split(","):
            part = part.strip()
            if not part:
                continue
            orig, alias = (x.strip() for x in part.split(" as ", 1)) if " as " in part else (part, part)
            if not (_JS_IDENT_RE.match(orig) and _JS_IDENT_RE.match(alias)):
                continue
            if from_file is not None:
                reexports[alias] = (from_file, orig)
            elif orig in top_scope.local_funcs:
                top_scope.local_funcs[orig].is_exported = True
                exported_funcs[alias] = top_scope.local_funcs[orig]
            else:
                exported_consts.add(alias)

    model = _JsFileModel(
        file_name=file_name,
        raw=raw,
        masked=masked,
        line_comments=line_comments,
        line_starts=line_starts,
        top_scope=top_scope,
        funcs=dict(top_scope.local_funcs),
        methods=methods,
        class_methods=class_methods,
        exported_funcs=exported_funcs,
        exported_consts=exported_consts,
        reexports=reexports,
        imports_named=imports_named,
        imports_ns=imports_ns,
    )
    _detect_sink_wrappers(model)
    return model


def _split_top_level_ternary(masked: str, start: int, end: int) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]] | None:
    """Split ``cond ? then : else`` at depth 0 (ignoring ``?.`` and ``??``)."""
    i = start
    paren = bracket = brace = 0
    q_pos = -1
    q_depth = 0
    while i < end:
        c = masked[i]
        if c == "`":
            eb = _find_masked_template_end(masked, i)
            if eb == -1 or eb >= end:
                return None
            i = eb + 1
            continue
        if c == "(":
            paren += 1
        elif c == ")":
            paren = max(0, paren - 1)
        elif c == "[":
            bracket += 1
        elif c == "]":
            bracket = max(0, bracket - 1)
        elif c == "{":
            brace += 1
        elif c == "}":
            brace = max(0, brace - 1)
        elif paren == 0 and bracket == 0 and brace == 0:
            if c == ",":
                # Comma operator has lower precedence than ternary (`a, b ? c : d`).
                return None
            if q_pos == -1:
                if c == "=" and i + 1 < end and masked[i + 1] == ">":
                    # Arrow function `x => c ? a : b` has assignment precedence (lower than ternary).
                    return None
                for op in _JS_ASSIGN_OPS:
                    if not masked.startswith(op, i):
                        continue
                    if op == "=":
                        if i > start and masked[i - 1] in ("=", "!", "<", ">"):
                            continue
                        if i + 1 < end and masked[i + 1] in ("=", ">"):
                            continue
                    # Assignment before `?` (`x += c ? a : b`) parses as `x += (c ? a : b)`.
                    return None
            if c == "?":
                # Ignore `?.` optional chaining and `??` / `??=` nullish coalescing
                if i + 1 < end and masked[i + 1] in (".", "?"):
                    i += 2
                    continue
                if q_pos == -1:
                    q_pos = i
                    q_depth = 1
                else:
                    q_depth += 1
            elif c == ":" and q_pos != -1:
                q_depth -= 1
                if q_depth == 0:
                    return (
                        _trim_span(masked, start, q_pos),
                        _trim_span(masked, q_pos + 1, i),
                        _trim_span(masked, i + 1, end),
                    )
        i += 1
    return None


def _split_top_level_binary(masked: str, start: int, end: int, ops: tuple[str, ...]) -> list[tuple[int, int]] | None:
    """Split ``masked[start:end]`` by any operator in ``ops`` at nesting depth 0."""
    parts: list[tuple[int, int]] = []
    cur = start
    i = start
    paren = bracket = brace = 0
    prev_sig = ""
    while i < end:
        c = masked[i]
        if c == "`":
            eb = _find_masked_template_end(masked, i)
            if eb == -1 or eb >= end:
                break
            i = eb + 1
            prev_sig = "`"
            continue
        if c == "(":
            paren += 1
            prev_sig = "("
            i += 1
            continue
        if c == ")":
            paren = max(0, paren - 1)
            prev_sig = ")"
            i += 1
            continue
        if c == "[":
            bracket += 1
            prev_sig = "["
            i += 1
            continue
        if c == "]":
            bracket = max(0, bracket - 1)
            prev_sig = "]"
            i += 1
            continue
        if c == "{":
            brace += 1
            prev_sig = "{"
            i += 1
            continue
        if c == "}":
            brace = max(0, brace - 1)
            prev_sig = "}"
            i += 1
            continue
        if paren == 0 and bracket == 0 and brace == 0:
            matched_op: str | None = None
            for op in ops:
                if masked.startswith(op, i):
                    if op in ("+", "-"):
                        # Skip unary `+/-`, `++`/`--`, `+=`/`-=`, and scientific exponent `1e+9`/`1e-9`
                        if i + 1 < end and masked[i + 1] in (op, "="):
                            continue
                        if prev_sig in ("", "(", "[", "{", ",", ";", ":", "?", "!", "&", "|", "+", "-", "*", "/", "%", "<", ">", "="):
                            continue
                        if (
                            i >= start + 2
                            and masked[i - 1] in ("e", "E")
                            and (masked[i - 2].isdigit() or masked[i - 2] == ".")
                        ):
                            continue
                    if op == "==" and i + 2 < end and masked[i + 2] == "=":
                        continue
                    if op == "!=" and i + 2 < end and masked[i + 2] == "=":
                        continue
                    if op == ">" and i > start and masked[i - 1] in ("=", ">"):
                        continue
                    if op == "<" and i > start and masked[i - 1] == "<":
                        continue
                    if op in ("<", ">") and i + 1 < end and masked[i + 1] in ("=", op):
                        continue
                    if op in ("&", "|") and i + 1 < end and masked[i + 1] in (op, "="):
                        continue
                    if op in ("&&", "||", "??") and i + 2 < end and masked[i + 2] == "=":
                        continue
                    if op in ("in", "instanceof"):
                        if i > start and (masked[i - 1].isalnum() or masked[i - 1] in ("_", "$", ".")):
                            continue
                        prev_k = i - 1
                        while prev_k >= start and masked[prev_k].isspace():
                            prev_k -= 1
                        if prev_k >= start and masked[prev_k] == ".":
                            continue
                        if i + len(op) < end and (masked[i + len(op)].isalnum() or masked[i + len(op)] in ("_", "$")):
                            continue
                    matched_op = op
                    break
            if matched_op is not None:
                parts.append(_trim_span(masked, cur, i))
                i += len(matched_op)
                cur = i
                prev_sig = matched_op[-1]
                continue
        if not c.isspace():
            prev_sig = c
        i += 1
    if not parts:
        return None
    parts.append(_trim_span(masked, cur, end))
    return parts


_JS_ASSIGN_OPS: Final[tuple[str, ...]] = (
    ">>>=",
    "<<=",
    ">>=",
    "**=",
    "&&=",
    "||=",
    "??=",
    "+=",
    "-=",
    "*=",
    "/=",
    "%=",
    "&=",
    "^=",
    "|=",
    "=",
)
_JS_NUMERIC_ASSIGN_OPS: Final[frozenset[str]] = frozenset(
    {"-=", "*=", "/=", "%=", "**=", "<<=", ">>=", ">>>=", "&=", "^=", "|="}
)


def _split_top_level_assignment(
    masked: str, start: int, end: int
) -> tuple[str, tuple[int, int], tuple[int, int]] | None:
    """Split a top-level assignment ``lhs <op> rhs`` ONLY if it precedes any top-level ternary ``?``."""
    i = start
    paren = bracket = brace = 0
    while i < end:
        c = masked[i]
        if c == "`":
            eb = _find_masked_template_end(masked, i)
            if eb == -1 or eb >= end:
                return None
            i = eb + 1
            continue
        if c == "(":
            paren += 1
        elif c == ")":
            paren = max(0, paren - 1)
        elif c == "[":
            bracket += 1
        elif c == "]":
            bracket = max(0, bracket - 1)
        elif c == "{":
            brace += 1
        elif c == "}":
            brace = max(0, brace - 1)
        elif paren == 0 and bracket == 0 and brace == 0:
            # Stop if a ternary `?` comes before any assignment (`cond ? x = a : b`)
            if c == "?" and not (i + 1 < end and masked[i + 1] in (".", "?")):
                return None
            for op in _JS_ASSIGN_OPS:
                if not masked.startswith(op, i):
                    continue
                if op == "=":
                    if i > start and masked[i - 1] in ("=", "!", "<", ">"):
                        continue
                    if i + 1 < end and masked[i + 1] in ("=", ">"):
                        continue
                lhs = _trim_span(masked, start, i)
                rhs = _trim_span(masked, i + len(op), end)
                if lhs[0] < lhs[1] and rhs[0] < rhs[1]:
                    return op, lhs, rhs
                return None
        i += 1
    return None


_JS_CALLEE_OP_KEYWORDS: Final[frozenset[str]] = frozenset(
    {
        "in",
        "instanceof",
        "typeof",
        "void",
        "delete",
        "await",
        "yield",
        "new",
        "return",
        "throw",
        "case",
    }
)


def _has_top_level_operator(masked: str, start: int, end: int) -> bool:
    """Return True if ``masked[start:end]`` contains any depth-0 operator (not valid in a bare callee)."""
    i = start
    paren = bracket = brace = 0
    while i < end:
        c = masked[i]
        if c == "`":
            eb = _find_masked_template_end(masked, i)
            if eb == -1 or eb >= end:
                return True
            i = eb + 1
            continue
        if c == "(":
            paren += 1
        elif c == ")":
            paren = max(0, paren - 1)
        elif c == "[":
            bracket += 1
        elif c == "]":
            bracket = max(0, bracket - 1)
        elif c == "{":
            brace += 1
        elif c == "}":
            brace = max(0, brace - 1)
        elif paren == 0 and bracket == 0 and brace == 0:
            if c in "+-*/%=,;:&|^~!<>":
                return True
            if c == "?" and not (i + 1 < end and masked[i + 1] == "."):
                return True
            if c.isalpha() or c in ("_", "$"):
                j = i + 1
                while j < end and (masked[j].isalnum() or masked[j] in ("_", "$")):
                    j += 1
                tok = masked[i:j]
                if tok in _JS_CALLEE_OP_KEYWORDS:
                    prev_k = i - 1
                    while prev_k >= start and masked[prev_k].isspace():
                        prev_k -= 1
                    if prev_k < start or masked[prev_k] != ".":
                        return True
                i = j
                continue
        i += 1
    return False


def _find_top_level_call(masked: str, start: int, end: int) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """If ``masked[start:end]`` is a single call ``callee(args)``, return ``((c_s, c_e), (a_s, a_e))``."""
    if start >= end or masked[end - 1] != ")":
        return None
    # Walk backwards from matching `(` of the final `)`
    depth = 1
    i = end - 2
    while i >= start and depth > 0:
        c = masked[i]
        if c == ")":
            depth += 1
        elif c == "(":
            depth -= 1
            if depth == 0:
                cs, ce = _trim_span(masked, start, i)
                # Strip optional call `callee?.(args)`
                if ce >= cs + 2 and masked[ce - 2 : ce] == "?.":
                    cs, ce = _trim_span(masked, cs, ce - 2)
                if cs < ce and not _has_top_level_operator(masked, cs, ce):
                    return (cs, ce), (i + 1, end - 1)
                return None
        i -= 1
    return None


def _split_top_level_member_tail(masked: str, start: int, end: int) -> tuple[tuple[int, int], str] | None:
    """Split trailing ``.prop``, ``?.prop``, or ``.#prop`` at depth 0: returns ``((recv_s, recv_e), prop_name)``."""
    i = end - 1
    while i >= start and (masked[i].isalnum() or masked[i] in ("_", "$")):
        i -= 1
    if i >= start and masked[i] == "#":
        i -= 1
    prop_start = i + 1
    if prop_start >= end:
        return None
    prop = masked[prop_start:end]
    if not _JS_MEMBER_IDENT_RE.match(prop):
        return None
    while i >= start and masked[i].isspace():
        i -= 1
    if i < start or masked[i] != ".":
        return None
    dot_pos = i
    if dot_pos > start and masked[dot_pos - 1] == "?":
        dot_pos -= 1
    rs, re_ = _trim_span(masked, start, dot_pos)
    if rs >= re_:
        return None
    return (rs, re_), prop


def _parse_js_object_literal_keys(
    raw: str, masked: str, obj_s: int, obj_e: int
) -> tuple[dict[str, tuple[int, int]], set[str], bool] | None:
    """Parse an object literal ``{ ... }`` left-to-right, tracking overwrites, spreads, and computed keys.

    Returns ``(explicit_keys, spread_tainted_keys, has_any_spread_or_computed)`` or ``None`` if not an object literal.
    """
    os_, oe = _strip_outer_parens(masked, obj_s, obj_e)
    if os_ >= oe or masked[os_] != "{" or masked[oe - 1] != "}":
        return None
    cb = _find_matching_delim(masked, os_, "{", "}")
    if cb != oe - 1:
        return None
    explicit_keys: dict[str, tuple[int, int]] = {}
    spread_tainted: set[str] = set()
    has_spread_or_computed = False
    for ps, pe in _split_top_level_spans(masked, os_ + 1, cb):
        seg_m = masked[ps:pe]
        if seg_m.startswith("..."):
            has_spread_or_computed = True
            spread_tainted.update(explicit_keys.keys())
            continue
        colon = _find_top_level_char(masked, ps, pe, ":")
        if colon != -1:
            key_m = masked[ps:colon].strip()
            if key_m.startswith("["):
                # Computed property `[expr]: val` may overwrite any key!
                has_spread_or_computed = True
                spread_tainted.update(explicit_keys.keys())
                continue
            kname = raw[ps:colon].strip().strip("'\"")
            if kname:
                explicit_keys[kname] = _trim_span(masked, colon + 1, pe)
                spread_tainted.discard(kname)
        else:
            kname = raw[ps:pe].strip()
            if _JS_IDENT_RE.match(kname):
                explicit_keys[kname] = (ps, pe)
                spread_tainted.discard(kname)
            else:
                # Method shorthand / getter / setter (e.g. `get subtitleHtml() { ... }`)
                has_spread_or_computed = True
                spread_tainted.update(explicit_keys.keys())
    return explicit_keys, spread_tainted, has_spread_or_computed


def _lookup_scope_var(scope: _JsScope | None, name: str) -> tuple[_JsScope, list[tuple[int, int]]] | None:
    cur = scope
    while cur is not None:
        if name in cur.tainted_vars:
            return None
        if name in cur.var_exprs:
            return cur, cur.var_exprs[name]
        cur = cur.parent
    return None


def _lookup_scope_array(scope: _JsScope | None, name: str) -> tuple[_JsScope, list[tuple[int, int]]] | None:
    cur = scope
    while cur is not None:
        if name in cur.tainted_vars:
            return None
        if name in cur.array_elem_exprs:
            return cur, cur.array_elem_exprs[name]
        cur = cur.parent
    return None


def _lookup_scope_const_obj(scope: _JsScope | None, name: str) -> tuple[_JsScope, list[tuple[int, int]]] | None:
    cur = scope
    while cur is not None:
        if name in cur.tainted_vars:
            return None
        if name in cur.const_obj_exprs:
            return cur, cur.const_obj_exprs[name]
        cur = cur.parent
    return None


def _lookup_scope_func(scope: _JsScope | None, name: str) -> _JsFuncDef | None:
    cur = scope
    while cur is not None:
        if name in cur.local_funcs:
            return cur.local_funcs[name]
        if name in cur.tainted_vars or name in cur.var_exprs:
            return None
        cur = cur.parent
    return None


def _is_import_shadowed(scope: _JsScope | None, top_scope: _JsScope, name: str) -> bool:
    """Return True if ``name`` is locally shadowed in a nested scope or tainted/redefined at top level."""
    cur = scope
    while cur is not None:
        if name in cur.tainted_vars or name in cur.local_funcs:
            return True
        if cur is not top_scope and (
            name in cur.var_exprs
            or name in cur.array_elem_exprs
            or name in cur.const_obj_exprs
            or name in cur.const_nested_obj_props
        ):
            return True
        cur = cur.parent
    return False


def _is_in_scope_set(scope: _JsScope | None, attr: str, name: str) -> bool:
    cur = scope
    while cur is not None:
        if name in getattr(cur, attr):
            return True
        cur = cur.parent
    return False


def _resolve_exported_func(
    sib: _JsFileModel,
    name: str,
    models_by_file: Mapping[str, _JsFileModel],
    depth: int = 0,
) -> tuple[_JsFileModel, _JsFuncDef] | None:
    """Resolve an exported function from ``sib``, following up to 2 re-export hops."""
    if name in sib.exported_funcs:
        return sib, sib.exported_funcs[name]
    if depth < 2 and name in sib.reexports:
        nxt_file, nxt_orig = sib.reexports[name]
        nxt_model = models_by_file.get(nxt_file)
        if nxt_model is not None:
            return _resolve_exported_func(nxt_model, nxt_orig, models_by_file, depth + 1)
    return None


def _resolve_exported_sink_wrapper(
    sib: _JsFileModel,
    name: str,
    models_by_file: Mapping[str, _JsFileModel],
    depth: int = 0,
) -> tuple[_JsFileModel, str, int, tuple[int, ...]] | None:
    """Resolve an exported sink wrapper from ``sib``, following up to 2 re-export hops."""
    if name in sib.exported_sink_wrappers:
        p_idx, positions = sib.exported_sink_wrappers[name]
        return sib, name, p_idx, positions
    if depth < 2 and name in sib.reexports:
        nxt_file, nxt_orig = sib.reexports[name]
        nxt_model = models_by_file.get(nxt_file)
        if nxt_model is not None:
            return _resolve_exported_sink_wrapper(nxt_model, nxt_orig, models_by_file, depth + 1)
    return None


def _is_js_escaper_expr(
    model: _JsFileModel,
    scope: _JsScope | None,
    start: int,
    end: int,
    models_by_file: Mapping[str, _JsFileModel],
    visiting: frozenset[str] = frozenset(),
    hop: int = 0,
    *,
    depth: int = 0,
    memo: _JsEvalMemo | None = None,
    cycle_flag: list[bool] | None = None,
) -> bool:
    if depth >= _JS_MAX_EXPR_DEPTH:
        if cycle_flag is not None:
            cycle_flag[0] = True
        return False
    s, e = _strip_outer_parens(model.masked, start, end)
    expr_raw = model.raw[s:e]
    if _is_in_scope_set(scope, "escaper_params", expr_raw):
        return True
    # 1. Local binding in scope FIRST (so params / local vars / local functions properly shadow imports!).
    if _JS_IDENT_RE.match(expr_raw):
        local_fn = _lookup_scope_func(scope, expr_raw)
        if local_fn is not None:
            return _fn_is_html_escaper(
                model,
                local_fn,
                models_by_file,
                visiting=visiting,
                hop=hop,
                depth=depth + 1,
                memo=memo,
                cycle_flag=cycle_flag,
            )
        if _is_import_shadowed(scope, model.top_scope, expr_raw):
            return False
        if expr_raw not in model.imports_named and _lookup_scope_var(scope, expr_raw) is not None:
            return False
    # 2. Explicit import binding: verify the imported implementation rather than trusting the name!
    if expr_raw in model.imports_named:
        sib_name, orig = model.imports_named[expr_raw]
        sib_model = models_by_file.get(sib_name)
        if sib_model is not None:
            resolved = _resolve_exported_func(sib_model, orig, models_by_file)
            return resolved is not None and _fn_is_html_escaper(
                resolved[0],
                resolved[1],
                models_by_file,
                visiting=visiting,
                hop=hop + 1,
                depth=depth + 1,
                memo=memo,
                cycle_flag=cycle_flag,
            )
        # Missing sibling file when directory/commit context was supplied -> deleted/broken import!
        if memo is not None and memo.has_sibling_context:
            return False
        return orig in _JS_BUILTIN_ESCAPERS
    # 3. Same-file class method `this.<method>`: verify body if defined in this file!
    if expr_raw.startswith("this."):
        mname = expr_raw[5:]
        target_m: _JsFuncDef | None = None
        for c_start, c_end, cls_map in model.class_methods:
            if c_start <= s <= c_end:
                target_m = cls_map.get(mname)
                break
        if target_m is None:
            target_m = model.methods.get(mname)
        if target_m is not None:
            return _fn_is_html_escaper(
                model,
                target_m,
                models_by_file,
                visiting=visiting,
                hop=hop,
                depth=depth + 1,
                memo=memo,
                cycle_flag=cycle_flag,
            )
    # 4. Fallback for true global `encodeURIComponent` or standalone snippets calling `escapeHtml`/`esc`/`this._escapeHtml`.
    return expr_raw in _JS_BUILTIN_ESCAPERS


def _is_static_replace_str_without_backrefs(raw: str, masked: str, start: int, end: int) -> bool:
    """Return True iff ``[start:end]`` is a static string/template literal with no JS ``$`` backrefs."""
    s, e = _strip_outer_parens(masked, start, end)
    if s >= e:
        return False
    if masked[s] in ('"', "'") and masked[e - 1] == masked[s]:
        q = masked[s]
        if masked.find(q, s + 1, e - 1) != -1:
            return False
        body = raw[s + 1 : e - 1]
    elif masked[s] == "`" and masked[e - 1] == "`":
        parsed = _extract_masked_template_interpolations(masked, s)
        if parsed is None or parsed[1] != e or parsed[0]:
            return False
        body = raw[s + 1 : e - 1]
    else:
        return False
    # Strip escaped `$$` (which produces a single literal `$`) before checking `$&`, ``$` ``, `$'`, `$<`, `$1`..`$99`.
    cleaned = body.replace("$$", "")
    return _JS_REPLACE_BACKREF_RE.search(cleaned) is None


def _is_safe_replace_arg(
    model: _JsFileModel,
    scope: _JsScope | None,
    arg_s: int,
    arg_e: int,
    models_by_file: Mapping[str, _JsFileModel],
    visiting: frozenset[str],
    hop: int,
    *,
    recv_is_safe: bool,
    depth: int = 0,
    memo: _JsEvalMemo | None = None,
    cycle_flag: list[bool] | None = None,
) -> bool:
    """Verify the 2nd argument of ``.replace(pat, repl)`` (safe string expr or safe callback)."""
    if depth >= _JS_MAX_EXPR_DEPTH:
        if cycle_flag is not None:
            cycle_flag[0] = True
        return False
    if recv_is_safe:
        if _is_js_expr_safe(
            model, scope, arg_s, arg_e, models_by_file, visiting, hop,
            depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
        ):
            return True
    elif _is_static_replace_str_without_backrefs(model.raw, model.masked, arg_s, arg_e):
        return True
    cb_fn = _parse_arrow_or_func_expr(
        model.raw, model.masked, arg_s, arg_e, "<replace_cb>", model.file_name, scope
    )
    if cb_fn is None:
        return False
    extra_safe: set[str] | None = None
    if recv_is_safe and cb_fn._param_slots:
        # Every capture group passed to `.replace(re, cb)` is a substring of safe `recv`.
        extra_safe = set(_param_slot_local_names(cb_fn._param_slots))
    return _is_func_call_result_safe(
        model,
        cb_fn,
        [],
        model,
        scope,
        models_by_file,
        visiting,
        hop,
        extra_safe_params=extra_safe,
        bind_defaults_for_missing_args=False,
        depth=depth + 1,
        memo=memo,
        cycle_flag=cycle_flag,
    )


def _fn_is_html_escaper(
    model: _JsFileModel,
    fn: _JsFuncDef,
    models_by_file: Mapping[str, _JsFileModel] | None = None,
    visiting: frozenset[str] = frozenset(),
    hop: int = 0,
    *,
    depth: int = 0,
    memo: _JsEvalMemo | None = None,
    cycle_flag: list[bool] | None = None,
) -> bool:
    """Return True iff every return expression of ``fn`` performs a global full HTML-escape ``.replace``."""
    if depth >= _JS_MAX_EXPR_DEPTH:
        if cycle_flag is not None:
            cycle_flag[0] = True
        return False
    cache_key = (model.file_name, fn.body_start)
    if memo is not None and cache_key in memo.escaper_cache:
        return memo.escaper_cache[cache_key]
    esc_key = f"esc:{model.file_name}:{fn.name}:{fn.body_start}"
    if esc_key in visiting:
        if cycle_flag is not None:
            cycle_flag[0] = True
        return False
    next_v = visiting | {esc_key}
    sub_cycle = [False]
    returns = _extract_func_return_spans(model.masked, fn)
    if not returns:
        if memo is not None:
            memo.escaper_cache[cache_key] = False
        return False
    m_map = models_by_file if models_by_file is not None else {model.file_name: model}
    fn_scope = (
        _JsScope(parent=fn.owner_scope or model.top_scope)
        if fn.is_expr_body
        else _build_js_scope(
            model.raw,
            model.masked,
            fn.body_start,
            fn.body_end,
            file_name=model.file_name,
            parent=fn.owner_scope or model.top_scope,
        )
    )
    ok = True
    for rs, re_ in returns:
        # Support both single `.replace(/[&<>"']/g, ...)` and chained
        # `.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#039;")`.
        cur_s, cur_e = _strip_outer_parens(model.masked, rs, re_)
        covered: set[str] = set()
        steps = 0
        while steps < 12:
            steps += 1
            call_info = _find_top_level_call(model.masked, cur_s, cur_e)
            if call_info is None:
                break
            (cs, ce), (as_, ae) = call_info
            mem = _split_top_level_member_tail(model.masked, cs, ce)
            if mem is None or mem[1] not in {"replace", "replaceAll"}:
                break
            args = _split_top_level_spans(model.masked, as_, ae)
            if len(args) != 2:
                break
            matched_chars = _regex_html_escaped_chars(model.raw[args[0][0] : args[0][1]])
            if not matched_chars:
                break
            if not _is_safe_replace_arg(
                model,
                fn_scope,
                args[1][0],
                args[1][1],
                m_map,
                next_v,
                hop,
                recv_is_safe=False,
                depth=depth + 1,
                memo=memo,
                cycle_flag=sub_cycle,
            ):
                covered.clear()
                break
            covered.update(matched_chars)
            if {"<", ">", '"', "'"}.issubset(covered):
                break
            cur_s, cur_e = _strip_outer_parens(model.masked, mem[0][0], mem[0][1])
        if not {"<", ">", '"', "'"}.issubset(covered):
            ok = False
            break
    if sub_cycle[0] and cycle_flag is not None:
        cycle_flag[0] = True
    if memo is not None and (ok or not sub_cycle[0]):
        memo.escaper_cache[cache_key] = ok
    return ok


def _fn_is_safe_placeholder_fill(model: _JsFileModel, fn: _JsFuncDef) -> bool:
    """Return True iff ``fn(text, values)`` only substitutes ``{key}`` tokens in ``text`` from ``values``."""
    if not fn._param_slots or len(fn._param_slots) < 2:
        return False
    if fn._param_slots[0].kind != "ident" or fn._param_slots[1].kind != "ident":
        return False
    p0, p1 = fn._param_slots[0].local_name, fn._param_slots[1].local_name
    if not p0 or not p1:
        return False
    returns = _extract_func_return_spans(model.masked, fn)
    if len(returns) != 1:
        return False
    rs, re_ = _strip_outer_parens(model.masked, returns[0][0], returns[0][1])
    call_info = _find_top_level_call(model.masked, rs, re_)
    if call_info is None:
        return False
    (cs, ce), (as_, ae) = call_info
    mem = _split_top_level_member_tail(model.masked, cs, ce)
    if mem is None or mem[1] != "replace":
        return False
    recv_txt = model.raw[mem[0][0] : mem[0][1]].strip()
    if recv_txt not in {p0, f"String({p0})"}:
        return False
    args = _split_top_level_spans(model.masked, as_, ae)
    if len(args) != 2:
        return False
    cb = _parse_arrow_or_func_expr(
        model.raw, model.masked, args[1][0], args[1][1], "<fill_cb>", model.file_name, fn.owner_scope
    )
    if cb is None or not cb._param_slots:
        return False
    cb_params = set(_param_slot_local_names(cb._param_slots))
    cb_rets = _extract_func_return_spans(model.masked, cb)
    if not cb_rets:
        return False
    allowed_idents = cb_params | {p1, "String", "Number", "null", "undefined", "typeof"}
    for crs, cre in cb_rets:
        for tok in re.findall(r"[A-Za-z_$][A-Za-z0-9_$]*", model.masked[crs:cre]):
            if tok not in allowed_idents:
                return False
    return True


def _is_array_of_safe_elements(
    model: _JsFileModel,
    scope: _JsScope | None,
    start: int,
    end: int,
    models_by_file: Mapping[str, _JsFileModel],
    visiting: frozenset[str],
    hop: int,
    *,
    depth: int = 0,
    memo: _JsEvalMemo | None = None,
    cycle_flag: list[bool] | None = None,
) -> bool:
    """Return True when ``model.masked[start:end]`` evaluates to an array whose elements are all safe."""
    if depth >= _JS_MAX_EXPR_DEPTH:
        if cycle_flag is not None:
            cycle_flag[0] = True
        return False
    s, e = _strip_outer_parens(model.masked, start, end)
    if s >= e:
        return False
    if memo is None:
        memo = _JsEvalMemo()
    mkey = ("arr", model.file_name, scope.uid if scope is not None else 0, s, e, hop)
    if mkey in memo.expr_cache:
        return memo.expr_cache[mkey]
    sub_cycle = [False]

    def _eval() -> bool:
        # 0a. Comma operator `a, b, c` (lowest precedence -> evaluates to LAST operand)
        comma_parts = _split_top_level_spans(model.masked, s, e, sep=",")
        if len(comma_parts) > 1:
            return _is_array_of_safe_elements(
                model, scope, comma_parts[-1][0], comma_parts[-1][1], models_by_file, visiting, hop,
                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
            )
        # 0b. Assignment expressions (`=`, `&&=`, `||=`, `??=`) before ternary!
        assign_info = _split_top_level_assignment(model.masked, s, e)
        if assign_info is not None:
            a_op, (al_s, al_e), (ar_s, ar_e) = assign_info
            if a_op in ("=", "&&="):
                return _is_array_of_safe_elements(
                    model, scope, ar_s, ar_e, models_by_file, visiting, hop,
                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                )
            if a_op in ("||=", "??="):
                return _is_array_of_safe_elements(
                    model, scope, al_s, al_e, models_by_file, visiting, hop,
                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                ) and _is_array_of_safe_elements(
                    model, scope, ar_s, ar_e, models_by_file, visiting, hop,
                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                )
            return False
        # Iterative ternary flattening: `c1 ? [safe] : c2 ? [safe2] : []`
        tern = _split_top_level_ternary(model.masked, s, e)
        if tern is not None:
            work: list[tuple[int, int]] = [tern[2], tern[1]]
            branches: list[tuple[int, int]] = []
            while work:
                ts, te = _trim_span(model.masked, *work.pop())
                ws, we = _strip_outer_parens(model.masked, ts, te)
                if ws > ts and len(_split_top_level_spans(model.masked, ws, we, sep=",")) > 1:
                    branches.append((ws, we))
                    continue
                sub_t = _split_top_level_ternary(model.masked, ws, we)
                if sub_t is not None:
                    work.append(sub_t[2])
                    work.append(sub_t[1])
                else:
                    branches.append((ws, we))
            return all(
                _is_array_of_safe_elements(
                    model, scope, bs, be, models_by_file, visiting, hop,
                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                )
                for bs, be in branches
            )
        # Logical `||` / `??`: safe array iff EVERY operand is a safe array
        or_parts = _split_top_level_binary(model.masked, s, e, ("||", "??"))
        if or_parts is not None:
            return all(
                _is_array_of_safe_elements(
                    model, scope, ps, pe, models_by_file, visiting, hop,
                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                )
                for ps, pe in or_parts
            )
        # Logical `&&`: safe array iff LAST operand is a safe array
        and_parts = _split_top_level_binary(model.masked, s, e, ("&&",))
        if and_parts is not None:
            return _is_array_of_safe_elements(
                model, scope, and_parts[-1][0], and_parts[-1][1], models_by_file, visiting, hop,
                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
            )
        # Strip `.filter(...)` / `.slice(...)` / `.reverse()` / `.sort(...)` or check `.map` / `.split` / `.match` / fn call
        call_info = _find_top_level_call(model.masked, s, e)
        if call_info is not None:
            (cs, ce), (as_, ae) = call_info
            mem = _split_top_level_member_tail(model.masked, cs, ce)
            if mem is not None:
                (rs, re_), prop = mem
                if prop in {"filter", "slice", "reverse", "sort", "flat"}:
                    return _is_array_of_safe_elements(
                        model, scope, rs, re_, models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    )
                if prop in {"split", "match"}:
                    return _is_js_expr_safe(
                        model, scope, rs, re_, models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    )
                if prop == "map":
                    args = _split_top_level_spans(model.masked, as_, ae)
                    if args:
                        return _is_map_callback_safe(
                            model, scope, rs, re_, args[0][0], args[0][1], models_by_file, visiting, hop,
                            depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                        )
                if prop == "concat":
                    if not _is_array_of_safe_elements(
                        model, scope, rs, re_, models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    ):
                        return False
                    for arg_s, arg_e in _split_top_level_spans(model.masked, as_, ae):
                        if not (
                            _is_array_of_safe_elements(
                                model, scope, arg_s, arg_e, models_by_file, visiting, hop,
                                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                            )
                            or _is_js_expr_safe(
                                model, scope, arg_s, arg_e, models_by_file, visiting, hop,
                                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                            )
                        ):
                            return False
                    return True
            else:
                # Direct function call returning a safe array (e.g. `addressParts(t, address)`)
                cname = model.raw[cs:ce].strip()
                if _JS_IDENT_RE.match(cname):
                    arg_spans = _split_top_level_spans(model.masked, as_, ae)
                    lfn = _lookup_scope_func(scope, cname)
                    if lfn is not None:
                        return _is_func_call_result_safe(
                            model, lfn, arg_spans, model, scope, models_by_file, visiting, hop,
                            expect_array=True, depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                        )
                    if cname in model.imports_named and hop < 2 and not _is_import_shadowed(scope, model.top_scope, cname):
                        sib_name, orig = model.imports_named[cname]
                        sib = models_by_file.get(sib_name)
                        resolved = _resolve_exported_func(sib, orig, models_by_file) if sib is not None else None
                        if resolved is not None:
                            return _is_func_call_result_safe(
                                resolved[0],
                                resolved[1],
                                arg_spans,
                                model,
                                scope,
                                models_by_file,
                                visiting,
                                hop + 1,
                                expect_array=True,
                                depth=depth + 1,
                                memo=memo,
                                cycle_flag=sub_cycle,
                            )
        # Array literal `[e1, e2, ...]` (supports nested tuple literals `[["a", "b"], ...]` and `...spread`)
        if model.masked[s] == "[" and model.masked[e - 1] == "]":
            cb = _find_matching_delim(model.masked, s, "[", "]")
            if cb == e - 1:
                elems = _split_top_level_spans(model.masked, s + 1, cb)
                for es, ee in elems:
                    if model.masked[es:ee].startswith("..."):
                        if not _is_array_of_safe_elements(
                            model, scope, es + 3, ee, models_by_file, visiting, hop,
                            depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                        ):
                            return False
                    elif model.masked[es] == "[" and model.masked[ee - 1] == "]":
                        if not _is_array_of_safe_elements(
                            model, scope, es, ee, models_by_file, visiting, hop,
                            depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                        ):
                            return False
                    elif not _is_js_expr_safe(
                        model, scope, es, ee, models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    ):
                        return False
                return True
        # Tracked local array variable (e.g. `optionsList`, `parts`, `geometryKeys`)
        ident = model.raw[s:e]
        if _JS_IDENT_RE.match(ident):
            key = f"arr:{model.file_name}:{ident}"
            if key in visiting:
                sub_cycle[0] = True
                return False
            next_v = visiting | {key}
            found_arr = _lookup_scope_array(scope, ident)
            if found_arr is not None:
                arr_scope, elem_spans = found_arr
                return bool(elem_spans) and all(
                    _is_js_expr_safe(
                        model, _narrow_scope_to_offset(arr_scope, es), es, ee, models_by_file, next_v, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    )
                    or _is_array_of_safe_elements(
                        model, _narrow_scope_to_offset(arr_scope, es), es, ee, models_by_file, next_v, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    )
                    for es, ee in elem_spans
                )
            found_var = _lookup_scope_var(scope, ident)
            if found_var is not None:
                var_scope, rhs_spans = found_var
                if rhs_spans and all(
                    _is_array_of_safe_elements(
                        model, var_scope, rs, re_, models_by_file, next_v, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    )
                    for rs, re_ in rhs_spans
                ):
                    return True
            if ident in model.imports_named and hop < 2 and not _is_import_shadowed(scope, model.top_scope, ident):
                sib_name, orig = model.imports_named[ident]
                sib = models_by_file.get(sib_name)
                if sib is not None and orig not in sib.top_scope.tainted_vars:
                    sib_arr = _lookup_scope_array(sib.top_scope, orig)
                    if sib_arr is not None:
                        a_scope, a_spans = sib_arr
                        return bool(a_spans) and all(
                            _is_js_expr_safe(
                                sib, a_scope, es, ee, models_by_file, next_v, hop + 1,
                                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                            )
                            or _is_array_of_safe_elements(
                                sib, a_scope, es, ee, models_by_file, next_v, hop + 1,
                                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                            )
                            for es, ee in a_spans
                        )
                    sib_var = _lookup_scope_var(sib.top_scope, orig)
                    if sib_var is not None:
                        v_scope, v_spans = sib_var
                        return bool(v_spans) and all(
                            _is_array_of_safe_elements(
                                sib, v_scope, rs, re_, models_by_file, next_v, hop + 1,
                                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                            )
                            for rs, re_ in v_spans
                        )
        return False

    res = _eval()
    if sub_cycle[0] and cycle_flag is not None:
        cycle_flag[0] = True
    if res or not sub_cycle[0]:
        memo.expr_cache[mkey] = res
    return res


def _is_map_callback_safe(
    model: _JsFileModel,
    scope: _JsScope | None,
    recv_s: int,
    recv_e: int,
    cb_s: int,
    cb_e: int,
    models_by_file: Mapping[str, _JsFileModel],
    visiting: frozenset[str],
    hop: int,
    *,
    depth: int = 0,
    memo: _JsEvalMemo | None = None,
    cycle_flag: list[bool] | None = None,
) -> bool:
    """Verify a ``.map(cb)`` callback returns safe HTML on every branch."""
    if depth >= _JS_MAX_EXPR_DEPTH:
        if cycle_flag is not None:
            cycle_flag[0] = True
        return False
    cs, ce = _strip_outer_parens(model.masked, cb_s, cb_e)
    # Direct escaper callback (e.g. `.map(esc)`, `.map(escapeHtml)`) always yields safe elements!
    if _is_js_escaper_expr(
        model, scope, cs, ce, models_by_file, visiting, hop,
        depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
    ):
        return True
    recv_safe = _is_array_of_safe_elements(
        model, scope, recv_s, recv_e, models_by_file, visiting, hop,
        depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
    )
    fn = _parse_arrow_or_func_expr(model.raw, model.masked, cs, ce, "<map_cb>", model.file_name, scope)
    if fn is None:
        # Callback passed by name (e.g. `.map(radio)`)
        cb_name = model.raw[cs:ce]
        if _JS_IDENT_RE.match(cb_name):
            fn = _lookup_scope_func(scope, cb_name)
            if fn is None and cb_name in model.imports_named and hop < 2 and not _is_import_shadowed(scope, model.top_scope, cb_name):
                sib_name, orig = model.imports_named[cb_name]
                sib = models_by_file.get(sib_name)
                resolved = _resolve_exported_func(sib, orig, models_by_file) if sib is not None else None
                if resolved is not None:
                    return _is_func_call_result_safe(
                        resolved[0],
                        resolved[1],
                        [],
                        model,
                        scope,
                        models_by_file,
                        visiting,
                        hop + 1,
                        bind_defaults_for_missing_args=False,
                        depth=depth + 1,
                        memo=memo,
                        cycle_flag=cycle_flag,
                    )
    if fn is None:
        return False

    # - Slot 0 (element, or its destructured bindings with safe defaults) is safe ONLY if recv_safe!
    # - Slot 1 (array index in `.map((item, index, arr) => ...)`) is ALWAYS a safe integer (if default is safe)!
    # Evaluate callback param defaults in a child scope with callback param names pre-tainted so
    # `(item, idx = item)` never resolves `item` to an unrelated outer `const item = "safe"`.
    cb_safe_params: set[str] = set()
    slots = fn._param_slots or []
    def_scope = _JsScope(parent=scope)
    def_scope.tainted_vars.update(_param_slot_local_names(slots))
    if recv_safe and slots:
        slot0 = slots[0]
        if slot0.kind == "ident" and slot0.local_name:
            if slot0.default_span is None or _is_js_expr_safe(
                model, def_scope, slot0.default_span[0], slot0.default_span[1], models_by_file, visiting, hop,
                depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
            ):
                cb_safe_params.add(slot0.local_name)
                def_scope.tainted_vars.discard(slot0.local_name)
                def_scope.safe_params.add(slot0.local_name)
                def_scope.uid = next(_JS_SCOPE_UID)
        elif slot0.kind in ("object", "array"):
            for _, lnm, def_span in slot0.fields:
                if lnm and (
                    def_span is None
                    or _is_js_expr_safe(
                        model, def_scope, def_span[0], def_span[1], models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
                    )
                ):
                    cb_safe_params.add(lnm)
                    def_scope.tainted_vars.discard(lnm)
                    def_scope.safe_params.add(lnm)
                    def_scope.uid = next(_JS_SCOPE_UID)
    if len(slots) >= 2:
        slot1 = slots[1]
        if slot1.kind == "ident" and slot1.local_name:
            if slot1.default_span is None or _is_js_expr_safe(
                model, def_scope, slot1.default_span[0], slot1.default_span[1], models_by_file, visiting, hop,
                depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
            ):
                cb_safe_params.add(slot1.local_name)

    return _is_func_call_result_safe(
        model,
        fn,
        arg_spans=[],
        caller_model=model,
        caller_scope=scope,
        models_by_file=models_by_file,
        visiting=visiting,
        hop=hop,
        extra_safe_params=cb_safe_params,
        allow_array_return=True,
        bind_defaults_for_missing_args=False,
        depth=depth + 1,
        memo=memo,
        cycle_flag=cycle_flag,
    )


def _is_func_call_result_safe(
    target_model: _JsFileModel,
    fn: _JsFuncDef,
    arg_spans: Sequence[tuple[int, int]],
    caller_model: _JsFileModel,
    caller_scope: _JsScope | None,
    models_by_file: Mapping[str, _JsFileModel],
    visiting: frozenset[str],
    hop: int,
    *,
    extra_safe_params: set[str] | None = None,
    allow_array_return: bool = False,
    expect_array: bool = False,
    bind_defaults_for_missing_args: bool = True,
    tuple_index: int | None = None,
    depth: int = 0,
    memo: _JsEvalMemo | None = None,
    cycle_flag: list[bool] | None = None,
) -> bool:
    """Evaluate whether calling ``fn`` with ``arg_spans`` provably returns safe HTML/text."""
    if depth >= _JS_MAX_EXPR_DEPTH:
        if cycle_flag is not None:
            cycle_flag[0] = True
        return False
    visit_key = f"fn:{target_model.file_name}:{fn.name}:{fn.body_start}"
    if visit_key in visiting:
        if cycle_flag is not None:
            cycle_flag[0] = True
        return False
    next_v = visiting | {visit_key}
    if _fn_is_html_escaper(
        target_model,
        fn,
        models_by_file,
        visiting=next_v,
        hop=hop,
        depth=depth + 1,
        memo=memo,
        cycle_flag=cycle_flag,
    ):
        return True

    fn_scope = (
        _JsScope(parent=fn.owner_scope or target_model.top_scope)
        if fn.is_expr_body
        else _build_js_scope(
            target_model.raw,
            target_model.masked,
            fn.body_start,
            fn.body_end,
            file_name=target_model.file_name,
            parent=fn.owner_scope or target_model.top_scope,
        )
    )
    if extra_safe_params:
        fn_scope.safe_params.update(extra_safe_params)

    # Bind arguments strictly by positional parameter slot (preserving object prop keys & spread taint!).
    # Pre-taint ALL parameter names BEFORE evaluating any default expressions so an unsafe earlier
    # param (e.g. `f(x, y = x)` with `f(raw)`) shadows any outer `const x = "safe"`, and bump
    # `fn_scope.uid` whenever `fn_scope` is mutated so `memo` never serves stale pre-finalization entries.
    slots = fn._param_slots or []
    for pname in _param_slot_local_names(slots):
        if pname not in fn_scope.safe_params:
            fn_scope.tainted_vars.add(pname)
        if pname not in fn_scope.safe_fn_params and pname not in fn_scope.escaper_params:
            fn_scope.local_funcs.pop(pname, None)

    def _promote_safe_param(name: str) -> None:
        fn_scope.tainted_vars.discard(name)
        fn_scope.safe_params.add(name)
        fn_scope.uid = next(_JS_SCOPE_UID)

    def _promote_escaper_param(name: str) -> None:
        fn_scope.escaper_params.add(name)
        fn_scope.uid = next(_JS_SCOPE_UID)

    def _promote_safe_fn_param(name: str) -> None:
        fn_scope.safe_fn_params.add(name)
        fn_scope.uid = next(_JS_SCOPE_UID)

    for slot_idx, slot in enumerate(slots):
        has_arg = slot_idx < len(arg_spans)
        if slot.kind == "object":
            if has_arg:
                parsed_obj = _parse_js_object_literal_keys(
                    caller_model.raw, caller_model.masked, arg_spans[slot_idx][0], arg_spans[slot_idx][1]
                )
                if parsed_obj is not None:
                    passed_keys, spread_tainted, has_spread = parsed_obj
                    for prop_key, local_name, def_span in slot.fields:
                        if not prop_key or not local_name:
                            continue
                        if prop_key in spread_tainted:
                            continue
                        if prop_key in passed_keys:
                            vs, ve = passed_keys[prop_key]
                            if _is_js_escaper_expr(
                                caller_model, caller_scope, vs, ve, models_by_file, next_v, hop,
                                depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
                            ):
                                _promote_escaper_param(local_name)
                            if _is_js_expr_safe(
                                caller_model, caller_scope, vs, ve, models_by_file, next_v, hop,
                                depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
                            ):
                                _promote_safe_param(local_name)
                        elif (
                            not has_spread
                            and bind_defaults_for_missing_args
                            and def_span is not None
                            and _is_js_expr_safe(
                                target_model, fn_scope, def_span[0], def_span[1], models_by_file, next_v, hop,
                                depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
                            )
                        ):
                            _promote_safe_param(local_name)
            elif bind_defaults_for_missing_args and slot.default_span is not None:
                # Caller omitted the entire destructured object param (e.g. `= {}`)
                parsed_def = _parse_js_object_literal_keys(
                    target_model.raw, target_model.masked, slot.default_span[0], slot.default_span[1]
                )
                if parsed_def is not None:
                    def_keys, def_tainted, def_has_spread = parsed_def
                    for prop_key, local_name, def_span in slot.fields:
                        if not prop_key or not local_name or prop_key in def_tainted:
                            continue
                        if prop_key in def_keys:
                            vs, ve = def_keys[prop_key]
                            if _is_js_expr_safe(
                                target_model, fn_scope, vs, ve, models_by_file, next_v, hop,
                                depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
                            ):
                                _promote_safe_param(local_name)
                        elif (
                            not def_has_spread
                            and def_span is not None
                            and _is_js_expr_safe(
                                target_model, fn_scope, def_span[0], def_span[1], models_by_file, next_v, hop,
                                depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
                            )
                        ):
                            _promote_safe_param(local_name)
        elif slot.kind == "ident" and slot.local_name:
            pname = slot.local_name
            if has_arg:
                vs, ve = arg_spans[slot_idx]
                if _is_js_escaper_expr(
                    caller_model, caller_scope, vs, ve, models_by_file, next_v, hop,
                    depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
                ):
                    _promote_escaper_param(pname)
                elif _is_js_expr_safe(
                    caller_model, caller_scope, vs, ve, models_by_file, next_v, hop,
                    depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
                ):
                    _promote_safe_param(pname)
                else:
                    arg_ident = caller_model.raw[vs:ve].strip()
                    if _JS_IDENT_RE.match(arg_ident):
                        local_cb = _lookup_scope_func(caller_scope, arg_ident)
                        if local_cb is not None and _is_func_call_result_safe(
                            caller_model,
                            local_cb,
                            [],
                            caller_model,
                            caller_scope,
                            models_by_file,
                            next_v,
                            hop,
                            bind_defaults_for_missing_args=False,
                            depth=depth + 1,
                            memo=memo,
                            cycle_flag=cycle_flag,
                        ):
                            _promote_safe_fn_param(pname)
            elif (
                bind_defaults_for_missing_args
                and slot.default_span is not None
                and _is_js_expr_safe(
                    target_model, fn_scope, slot.default_span[0], slot.default_span[1], models_by_file, next_v, hop,
                    depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
                )
            ):
                _promote_safe_param(pname)

    # Finalize `fn_scope` UID before evaluating return expressions so no pre-finalization memo can match.
    fn_scope.uid = next(_JS_SCOPE_UID)

    returns = _extract_func_return_spans(target_model.masked, fn)
    if not returns:
        return False
    for rs, re_ in returns:
        r_scope = _narrow_scope_to_offset(fn_scope, rs)
        if tuple_index is not None:
            ars, are = _strip_outer_parens(target_model.masked, rs, re_)
            if not (ars < are and target_model.masked[ars] == "[" and target_model.masked[are - 1] == "]"):
                return False
            cb = _find_matching_delim(target_model.masked, ars, "[", "]")
            if cb != are - 1:
                return False
            elems = _split_top_level_spans(target_model.masked, ars + 1, cb)
            if tuple_index >= len(elems):
                return False
            es, ee = elems[tuple_index]
            if not _is_js_expr_safe(
                target_model, r_scope, es, ee, models_by_file, next_v, hop,
                depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
            ):
                return False
        elif expect_array:
            if not _is_array_of_safe_elements(
                target_model, r_scope, rs, re_, models_by_file, next_v, hop,
                depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
            ):
                return False
        elif allow_array_return:
            if not (
                _is_js_expr_safe(
                    target_model, r_scope, rs, re_, models_by_file, next_v, hop,
                    depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
                )
                or _is_array_of_safe_elements(
                    target_model, r_scope, rs, re_, models_by_file, next_v, hop,
                    depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
                )
            ):
                return False
        else:
            if not _is_js_expr_safe(
                target_model, r_scope, rs, re_, models_by_file, next_v, hop,
                depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
            ):
                return False
    return True


def _lookup_nested_obj_props(
    scope: _JsScope | None, name: str
) -> tuple[_JsScope, dict[str, list[tuple[int, int]]]] | None:
    cur = scope
    while cur is not None:
        if name in cur.tainted_vars:
            return None
        if name in cur.const_nested_obj_props:
            return cur, cur.const_nested_obj_props[name]
        cur = cur.parent
    return None


def _expr_resolves_to_nested_obj(
    model: _JsFileModel,
    scope: _JsScope | None,
    start: int,
    end: int,
    visiting: frozenset[str],
    *,
    depth: int = 0,
) -> tuple[_JsScope, dict[str, list[tuple[int, int]]]] | None:
    """Resolve ``entry`` or ``WHO_CATALOG[k]`` or ``this._getWhoCatalogEntry(...)`` to a nested static table."""
    if depth >= _JS_MAX_EXPR_DEPTH:
        return None
    masked = model.masked
    raw = model.raw
    s, e = _strip_outer_parens(masked, start, end)
    if s >= e:
        return None
    # Iteratively unwrap ternary `cond ? WHO_CATALOG[k] : null` / `cond ? null : WHO_CATALOG[k]`
    # (rejecting top-level `,` and assignments so 1,500+ chained ternaries never overflow the stack).
    while True:
        ts, te = _trim_span(masked, s, e)
        s, e = _strip_outer_parens(masked, ts, te)
        if s >= e:
            return None
        if len(_split_top_level_spans(masked, s, e, sep=",")) > 1:
            return None
        if _split_top_level_assignment(masked, s, e) is not None:
            return None
        tern = _split_top_level_ternary(masked, s, e)
        if tern is None:
            break
        _, t_span, e_span = tern
        t_raw = raw[t_span[0] : t_span[1]].strip()
        e_raw = raw[e_span[0] : e_span[1]].strip()
        if e_raw in {"null", "undefined"}:
            s, e = t_span
            continue
        if t_raw in {"null", "undefined"}:
            s, e = e_span
            continue
        return None
    # Indexing `WHO_CATALOG[key]`
    if masked[e - 1] == "]":
        b_depth = 1
        k = e - 2
        while k >= s and b_depth > 0:
            if masked[k] == "]":
                b_depth += 1
            elif masked[k] == "[":
                b_depth -= 1
                if b_depth == 0:
                    os_, oe = _strip_outer_parens(masked, s, k)
                    oname = raw[os_:oe]
                    if _JS_IDENT_RE.match(oname):
                        return _lookup_nested_obj_props(scope, oname)
                    break
            k -= 1
    # Local variable `entry`
    ident = raw[s:e]
    if _JS_IDENT_RE.match(ident):
        key = f"nobj:{model.file_name}:{ident}"
        if key in visiting:
            return None
        found = _lookup_scope_var(scope, ident)
        if found is not None:
            v_scope, rhs_spans = found
            if len(rhs_spans) == 1:
                return _expr_resolves_to_nested_obj(
                    model, v_scope, rhs_spans[0][0], rhs_spans[0][1], visiting | {key}, depth=depth + 1
                )
        return None
    # Method call `this._getWhoCatalogEntry(...)`
    call_info = _find_top_level_call(masked, s, e)
    if call_info is not None:
        (cs, ce), _ = call_info
        mem = _split_top_level_member_tail(masked, cs, ce)
        if mem is not None and raw[mem[0][0] : mem[0][1]].strip() == "this" and mem[1] in model.methods:
            fn = model.methods[mem[1]]
            key = f"nfn:{model.file_name}:{fn.name}"
            if key in visiting:
                return None
            rets = _extract_func_return_spans(masked, fn)
            if len(rets) == 1:
                fn_scope = _build_js_scope(
                    raw, masked, fn.body_start, fn.body_end, file_name=model.file_name, parent=model.top_scope
                )
                return _expr_resolves_to_nested_obj(
                    model, fn_scope, rets[0][0], rets[0][1], visiting | {key}, depth=depth + 1
                )
    return None


def _is_static_nested_obj_prop_safe(
    model: _JsFileModel,
    scope: _JsScope | None,
    recv_s: int,
    recv_e: int,
    prop: str,
    models_by_file: Mapping[str, _JsFileModel],
    visiting: frozenset[str],
    hop: int,
    *,
    depth: int = 0,
    memo: _JsEvalMemo | None = None,
    cycle_flag: list[bool] | None = None,
) -> bool:
    if depth >= _JS_MAX_EXPR_DEPTH:
        if cycle_flag is not None:
            cycle_flag[0] = True
        return False
    found = _expr_resolves_to_nested_obj(model, scope, recv_s, recv_e, visiting, depth=depth + 1)
    if found is None:
        return False
    obj_scope, props_map = found
    val_spans = props_map.get(prop)
    if not val_spans:
        return False
    nprop_key = f"nprop:{model.file_name}:{obj_scope.uid}:{prop}:{val_spans[0][0]}"
    if nprop_key in visiting:
        if cycle_flag is not None:
            cycle_flag[0] = True
        return False
    next_v = visiting | {nprop_key}
    return all(
        _is_js_expr_safe(
            model, obj_scope, vs, ve, models_by_file, next_v, hop,
            depth=depth + 1, memo=memo, cycle_flag=cycle_flag,
        )
        for vs, ve in val_spans
    )


def _is_verified_sibling_prop_callback(
    prop_name: str,
    caller_model: _JsFileModel,
    models_by_file: Mapping[str, _JsFileModel],
    visiting: frozenset[str],
    hop: int,
    *,
    depth: int = 0,
    memo: _JsEvalMemo | None = None,
    cycle_flag: list[bool] | None = None,
) -> bool:
    """Return True iff sibling modules pass ``prop_name: (args) => safeHtml`` and EVERY such provider is verified safe."""
    if depth >= _JS_MAX_EXPR_DEPTH:
        if cycle_flag is not None:
            cycle_flag[0] = True
        return False
    key = f"ctx_cb:{prop_name}"
    if key in visiting:
        if cycle_flag is not None:
            cycle_flag[0] = True
        return False
    next_v = visiting | {key}
    pat = re.compile(rf"(?<![.\w$]){re.escape(prop_name)}\s*:\s*")
    found_any = False
    for sib_name, sib in models_by_file.items():
        if sib_name == caller_model.file_name:
            continue
        for m in pat.finditer(sib.masked):
            vs = m.end()
            ve = _extract_js_expr_end(sib.masked, vs, stop_at_comma=True)
            c_fn, c_scope = _find_enclosing_method_or_func(sib, m.start())
            if c_fn is not None:
                for pname in _param_slot_local_names(c_fn._param_slots):
                    if pname not in c_scope.safe_params:
                        c_scope.tainted_vars.add(pname)
                    if pname not in c_scope.safe_fn_params and pname not in c_scope.escaper_params:
                        c_scope.local_funcs.pop(pname, None)
            c_scope = _narrow_scope_to_offset(c_scope, m.start())
            cb_fn = _parse_arrow_or_func_expr(sib.raw, sib.masked, vs, ve, prop_name, sib.file_name, c_scope)
            if cb_fn is None:
                return False
            found_any = True
            if not _is_func_call_result_safe(
                sib,
                cb_fn,
                [],
                sib,
                c_scope,
                models_by_file,
                next_v,
                hop + 1,
                bind_defaults_for_missing_args=False,
                depth=depth + 1,
                memo=memo,
                cycle_flag=cycle_flag,
            ):
                return False
    return found_any


def _is_js_expr_safe(
    model: _JsFileModel,
    scope: _JsScope | None,
    start: int,
    end: int,
    models_by_file: Mapping[str, _JsFileModel],
    visiting: frozenset[str] = frozenset(),
    hop: int = 0,
    *,
    depth: int = 0,
    memo: _JsEvalMemo | None = None,
    cycle_flag: list[bool] | None = None,
) -> bool:
    """Fail-closed recursive safety checker for a JS expression slice ``[start:end]``."""
    if depth >= _JS_MAX_EXPR_DEPTH:
        if cycle_flag is not None:
            cycle_flag[0] = True
        return False
    masked = model.masked
    raw = model.raw
    s, e = _strip_outer_parens(masked, start, end)
    if s >= e:
        return True
    if memo is None:
        memo = _JsEvalMemo()
    mkey = ("expr", model.file_name, scope.uid if scope is not None else 0, s, e, hop)
    if mkey in memo.expr_cache:
        return memo.expr_cache[mkey]
    sub_cycle = [False]

    def _eval() -> bool:
        # 0a. Comma operator `a, b, c` (lowest precedence in JS -> evaluates to LAST operand)
        comma_parts = _split_top_level_spans(masked, s, e, sep=",")
        if len(comma_parts) > 1:
            return _is_js_expr_safe(
                model, scope, comma_parts[-1][0], comma_parts[-1][1], models_by_file, visiting, hop,
                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
            )

        # 0b. Assignment expressions (`=`, `+=`, `||=`, `??=`, `&&=`, numeric compound assigns)
        assign_info = _split_top_level_assignment(masked, s, e)
        if assign_info is not None:
            a_op, (al_s, al_e), (ar_s, ar_e) = assign_info
            if a_op in _JS_NUMERIC_ASSIGN_OPS:
                return True
            if a_op in ("=", "&&="):
                return _is_js_expr_safe(
                    model, scope, ar_s, ar_e, models_by_file, visiting, hop,
                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                )
            if a_op in ("+=", "||=", "??="):
                return _is_js_expr_safe(
                    model, scope, al_s, al_e, models_by_file, visiting, hop,
                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                ) and _is_js_expr_safe(
                    model, scope, ar_s, ar_e, models_by_file, visiting, hop,
                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                )
            return False

        # 1. Ternary `cond ? thenExpr : elseExpr` — flattened iteratively so 1,000+ chains never recurse!
        tern = _split_top_level_ternary(masked, s, e)
        if tern is not None:
            work: list[tuple[int, int]] = [tern[2], tern[1]]
            branches: list[tuple[int, int]] = []
            while work:
                ts, te = _trim_span(masked, *work.pop())
                ws, we = _strip_outer_parens(masked, ts, te)
                if ws > ts and len(_split_top_level_spans(masked, ws, we, sep=",")) > 1:
                    branches.append((ws, we))
                    continue
                sub_t = _split_top_level_ternary(masked, ws, we)
                if sub_t is not None:
                    work.append(sub_t[2])
                    work.append(sub_t[1])
                else:
                    branches.append((ws, we))
            return all(
                _is_js_expr_safe(
                    model, scope, bs, be, models_by_file, visiting, hop,
                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                )
                for bs, be in branches
            )

        # 2. Logical `||` and `??`: safe iff EVERY operand is safe
        or_parts = _split_top_level_binary(masked, s, e, ("||", "??"))
        if or_parts is not None:
            return all(
                _is_js_expr_safe(
                    model, scope, ps, pe, models_by_file, visiting, hop,
                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                )
                for ps, pe in or_parts
            )

        # 3. Logical `&&`: falsy JS values are always safe primitives -> safe iff LAST operand is safe
        and_parts = _split_top_level_binary(masked, s, e, ("&&",))
        if and_parts is not None:
            last_s, last_e = and_parts[-1]
            return _is_js_expr_safe(
                model, scope, last_s, last_e, models_by_file, visiting, hop,
                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
            )

        # 4. Comparison operators -> always boolean ("true" / "false")
        if _split_top_level_binary(masked, s, e, ("===", "!==", "==", "!=", "<=", ">=", "<", ">", "instanceof", "in")) is not None:
            return True

        # 5. Binary `+`: safe iff EVERY summand is safe (closes `esc(a) + b` and `` `ok` + raw ``!)
        plus_parts = _split_top_level_binary(masked, s, e, ("+",))
        if plus_parts is not None:
            return all(
                _is_js_expr_safe(
                    model, scope, ps, pe, models_by_file, visiting, hop,
                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                )
                for ps, pe in plus_parts
            )

        # 6. Pure numeric / bitwise binary operators -> always number/BigInt
        if _split_top_level_binary(masked, s, e, ("-", "*", "/", "%", "<<", ">>", ">>>", "&", "|", "^")) is not None:
            return True

        # 7. Unary operators (`!`, `+`, `-`, `~`, `typeof`, `void`)
        if masked[s] in ("!", "+", "-", "~"):
            return True
        if re.match(r"^(?:typeof|void)\b", masked[s:e]):
            return True

        # 8. Static string literals (`"..."` / `'...'`) spanning the entire expression
        if masked[s] in ('"', "'") and masked[e - 1] == masked[s]:
            q = masked[s]
            if masked.find(q, s + 1, e - 1) == -1:
                return True

        # 9. Template literal `` `...` `` spanning the entire expression
        if masked[s] == "`" and masked[e - 1] == "`":
            parsed = _extract_masked_template_interpolations(masked, s)
            if parsed is not None and parsed[1] == e:
                return all(
                    _is_js_expr_safe(
                        model, scope, is_, ie, models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    )
                    for is_, ie in parsed[0]
                )

        expr_r = raw[s:e]

        # 10. Numeric & boolean/nullish primitive literals
        if expr_r in {"true", "false", "null", "undefined", "NaN", "Infinity"}:
            return True
        if _JS_NUMBER_RE.match(expr_r):
            return True

        # 11. Safe numeric properties (`.length`, `.size`) & static nested-table property (`entry.class`)
        mem = _split_top_level_member_tail(masked, s, e)
        if mem is not None:
            (m_rs, m_re), m_prop = mem
            if m_prop in {"length", "size"}:
                return True
            if _is_static_nested_obj_prop_safe(
                model, scope, m_rs, m_re, m_prop, models_by_file, visiting, hop,
                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
            ):
                return True

        # 12. Constant lookup table indexing `OBJ[key]`, `{ a: "1" }[key]`, or `safeArrayExpr?.[idx]`
        if masked[e - 1] == "]":
            depth_br = 1
            k = e - 2
            while k >= s and depth_br > 0:
                if masked[k] == "]":
                    depth_br += 1
                elif masked[k] == "[":
                    depth_br -= 1
                    if depth_br == 0:
                        idx_txt = raw[k + 1 : e - 1].strip()
                        base_end = k
                        while base_end > s and masked[base_end - 1].isspace():
                            base_end -= 1
                        if base_end >= s + 2 and masked[base_end - 2 : base_end] == "?.":
                            base_end -= 2
                        obj_s, obj_e = _strip_outer_parens(masked, s, base_end)
                        if obj_s < obj_e:
                            obj_name = raw[obj_s:obj_e]
                            if _JS_IDENT_RE.match(obj_name):
                                found_obj = _lookup_scope_const_obj(scope, obj_name)
                                if found_obj is not None:
                                    obj_scope, val_spans = found_obj
                                    key = f"obj:{model.file_name}:{obj_name}"
                                    if key in visiting:
                                        sub_cycle[0] = True
                                    else:
                                        nv = visiting | {key}
                                        if all(
                                            _is_js_expr_safe(
                                                model, obj_scope, vs, ve, models_by_file, nv, hop,
                                                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                                            )
                                            for vs, ve in val_spans
                                        ):
                                            return True
                                # Imported constant object lookup (e.g. `SVG[name]` in panel-calibration-illustration.js)
                                if (
                                    obj_name in model.imports_named
                                    and hop < 2
                                    and not _is_import_shadowed(scope, model.top_scope, obj_name)
                                ):
                                    sib_name, orig = model.imports_named[obj_name]
                                    sib = models_by_file.get(sib_name)
                                    if sib is not None:
                                        sib_obj = _lookup_scope_const_obj(sib.top_scope, orig)
                                        if sib_obj is not None:
                                            obj_scope, val_spans = sib_obj
                                            key = f"obj:{sib.file_name}:{orig}"
                                            if key in visiting:
                                                sub_cycle[0] = True
                                            else:
                                                nv = visiting | {key}
                                                if all(
                                                    _is_js_expr_safe(
                                                        sib, obj_scope, vs, ve, models_by_file, nv, hop + 1,
                                                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                                                    )
                                                    for vs, ve in val_spans
                                                ):
                                                    return True
                            elif masked[obj_s] == "{" and masked[obj_e - 1] == "}":
                                cb = _find_matching_delim(masked, obj_s, "{", "}")
                                if cb == obj_e - 1:
                                    ok = True
                                    for ps, pe in _split_top_level_spans(masked, obj_s + 1, cb):
                                        if masked[ps:pe].startswith("..."):
                                            ok = False
                                            break
                                        colon = _find_top_level_char(masked, ps, pe, ":")
                                        if colon == -1 or not _is_js_expr_safe(
                                            model, scope, colon + 1, pe, models_by_file, visiting, hop,
                                            depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                                        ):
                                            ok = False
                                            break
                                    if ok:
                                        return True
                            elif _is_array_of_safe_elements(
                                model, scope, obj_s, obj_e, models_by_file, visiting, hop,
                                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                            ):
                                return True
                            elif idx_txt.isdigit():
                                # Single-element tuple indexing `localFn(args)[0]` delegated safely
                                # through `_is_func_call_result_safe` (enforcing `visiting` + param taint!).
                                c_info = _find_top_level_call(masked, obj_s, obj_e)
                                if c_info is not None:
                                    (lcs, lce), (las, lae) = c_info
                                    lname = raw[lcs:lce].strip()
                                    lfn = _lookup_scope_func(scope, lname) if _JS_IDENT_RE.match(lname) else None
                                    if lfn is not None and _is_func_call_result_safe(
                                        model,
                                        lfn,
                                        _split_top_level_spans(masked, las, lae),
                                        model,
                                        scope,
                                        models_by_file,
                                        visiting,
                                        hop,
                                        tuple_index=int(idx_txt),
                                        depth=depth + 1,
                                        memo=memo,
                                        cycle_flag=sub_cycle,
                                    ):
                                        return True
                        break
                k -= 1

        # 13. Identifier lookup in lexical scope (strictly by verified RHS, never by variable name!)
        if _JS_IDENT_RE.match(expr_r):
            if _is_in_scope_set(scope, "safe_params", expr_r):
                return True
            key = f"var:{model.file_name}:{expr_r}"
            if key in visiting:
                sub_cycle[0] = True
                return False
            found_var = _lookup_scope_var(scope, expr_r)
            if found_var is not None:
                var_scope, rhs_spans = found_var
                if rhs_spans and all(
                    _is_js_expr_safe(
                        model, _narrow_scope_to_offset(var_scope, rs), rs, re_, models_by_file, visiting | {key}, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    )
                    for rs, re_ in rhs_spans
                ):
                    return True
            # Destructured variable from a safe array expression or tuple-returning call
            cur_sc = scope
            while cur_sc is not None:
                if expr_r in cur_sc.tainted_vars:
                    return False
                if expr_r in cur_sc.array_destruct_idx:
                    ds, de, elem_idx = cur_sc.array_destruct_idx[expr_r]
                    call_d = _find_top_level_call(masked, ds, de)
                    if call_d is not None:
                        (dcs, dce), (das, dae) = call_d
                        dcname = raw[dcs:dce].strip()
                        if _JS_IDENT_RE.match(dcname):
                            d_args = _split_top_level_spans(masked, das, dae)
                            dfn = _lookup_scope_func(cur_sc, dcname)
                            if dfn is not None and _is_func_call_result_safe(
                                model, dfn, d_args, model, cur_sc, models_by_file, visiting | {key}, hop,
                                tuple_index=elem_idx, depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                            ):
                                return True
                if expr_r in cur_sc.array_destruct_src:
                    ds, de = cur_sc.array_destruct_src[expr_r]
                    if _is_array_of_safe_elements(
                        model, cur_sc, ds, de, models_by_file, visiting | {key}, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    ):
                        return True
                    break
                cur_sc = cur_sc.parent
            return False

        # 14. Function / method calls `callee(args...)` spanning the entire expression
        call_info = _find_top_level_call(masked, s, e)
        if call_info is not None:
            (cs, ce), (as_, ae) = call_info
            callee_r = raw[cs:ce].strip()
            arg_spans = _split_top_level_spans(masked, as_, ae)

            # 14a. Escapers (`escapeHtml`, `esc`, `this._escapeHtml`, escaper param, imported escaper)
            if _is_js_escaper_expr(
                model, scope, cs, ce, models_by_file, visiting, hop,
                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
            ):
                return True

            # 14b. Safe numeric / boolean built-ins
            if callee_r in _JS_NUMERIC_CALLEES or callee_r in _JS_BOOL_CALLEES or callee_r.startswith("Math."):
                return True

            # 14c. `String(x)` -> safe iff `x` is safe
            if callee_r == "String" and len(arg_spans) == 1:
                return _is_js_expr_safe(
                    model, scope, arg_spans[0][0], arg_spans[0][1], models_by_file, visiting, hop,
                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                )

            # 14d. IIFE `((...) => ...)(args)` / `(function(...) { ... })(args)`
            iife_fn = _parse_arrow_or_func_expr(raw, masked, cs, ce, "<iife>", model.file_name, scope)
            if iife_fn is not None:
                return _is_func_call_result_safe(
                    model, iife_fn, arg_spans, model, scope, models_by_file, visiting, hop,
                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                )

            # 14e. Method calls `recv.method(args)`
            call_mem = _split_top_level_member_tail(masked, cs, ce)
            if call_mem is not None:
                (rs, re_), mprop = call_mem
                recv_r = raw[rs:re_].strip()

                if mprop in _JS_BOOL_METHODS:
                    return True

                # `.join(sep)` -> safe iff sep is safe AND receiver is a provably safe array / `.map(safeCb)`
                if mprop == "join":
                    if arg_spans and not _is_js_expr_safe(
                        model, scope, arg_spans[0][0], arg_spans[0][1], models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    ):
                        return False
                    return _is_array_of_safe_elements(
                        model, scope, rs, re_, models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    )

                # `.replace(pattern, replacement)` -> safe if global non-sticky HTML-escaping regex OR safe recv & safe repl/cb
                if mprop in {"replace", "replaceAll"} and len(arg_spans) == 2:
                    pat_raw = raw[arg_spans[0][0] : arg_spans[0][1]]
                    if _is_full_html_escape_regex(pat_raw) and _is_safe_replace_arg(
                        model, scope, arg_spans[1][0], arg_spans[1][1], models_by_file, visiting, hop,
                        recv_is_safe=False, depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    ):
                        return True
                    if _is_js_expr_safe(
                        model, scope, rs, re_, models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    ) and _is_safe_replace_arg(
                        model, scope, arg_spans[1][0], arg_spans[1][1], models_by_file, visiting, hop,
                        recv_is_safe=True, depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    ):
                        return True
                    return False

                # Safe string & numeric formatting methods on a provably safe receiver
                if mprop in {
                    "trim",
                    "toLowerCase",
                    "toUpperCase",
                    "toLocaleLowerCase",
                    "slice",
                    "padStart",
                    "padEnd",
                    "toFixed",
                    "toPrecision",
                    "toExponential",
                }:
                    if _is_js_expr_safe(
                        model, scope, rs, re_, models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    ):
                        return all(
                            _is_js_expr_safe(
                                model, scope, a_s, a_e, models_by_file, visiting, hop,
                                depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                            )
                            for a_s, a_e in arg_spans
                        )
                    return False

                # Same-file class method `this._method(args)` / `this.#method(args)` (prefer enclosing class)
                if recv_r == "this":
                    target_method: _JsFuncDef | None = None
                    for c_start, c_end, cls_map in model.class_methods:
                        if c_start <= s <= c_end:
                            target_method = cls_map.get(mprop)
                            break
                    if target_method is None:
                        target_method = model.methods.get(mprop)
                    if target_method is not None:
                        return _is_func_call_result_safe(
                            model, target_method, arg_spans, model, scope, models_by_file, visiting, hop,
                            depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                        )

                # Verified context callback `this._context.<cb>(args)` passed from a sibling host module
                if recv_r == "this._context" and len(models_by_file) > 1 and hop < 2:
                    if _is_verified_sibling_prop_callback(
                        mprop, model, models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    ):
                        return True

                # Imported namespace helper `ns.helper(args)` (e.g. `geometry.geometrySummary(...)`, `text.units(...)`)
                if (
                    recv_r in model.imports_ns
                    and hop < 2
                    and not _is_import_shadowed(scope, model.top_scope, recv_r)
                ):
                    sib_name = model.imports_ns[recv_r]
                    sib = models_by_file.get(sib_name)
                    resolved = _resolve_exported_func(sib, mprop, models_by_file) if sib is not None else None
                    if resolved is not None:
                        return _is_func_call_result_safe(
                            resolved[0], resolved[1], arg_spans, model, scope, models_by_file, visiting, hop + 1,
                            depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                        )

            # 14f. Direct identifier function call `fn(args)`
            if _JS_IDENT_RE.match(callee_r):
                if _is_in_scope_set(scope, "safe_fn_params", callee_r):
                    return True
                if _is_in_scope_set(scope, "context_props", callee_r) and len(models_by_file) > 1 and hop < 2:
                    if _is_verified_sibling_prop_callback(
                        callee_r, model, models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    ):
                        return True
                local_fn = _lookup_scope_func(scope, callee_r)
                resolved_imp: tuple[_JsFileModel, _JsFuncDef] | None = None
                if (
                    local_fn is None
                    and callee_r in model.imports_named
                    and hop < 2
                    and not _is_import_shadowed(scope, model.top_scope, callee_r)
                ):
                    sib_name, orig = model.imports_named[callee_r]
                    sib = models_by_file.get(sib_name)
                    if sib is not None:
                        resolved_imp = _resolve_exported_func(sib, orig, models_by_file)

                # Structurally verified placeholder-fill helper `fill(safeTemplate, { k: safeVal, ... })`
                fill_target = (model, local_fn) if local_fn is not None else resolved_imp
                if (
                    fill_target is not None
                    and len(arg_spans) == 2
                    and _fn_is_safe_placeholder_fill(fill_target[0], fill_target[1])
                    and _is_js_expr_safe(
                        model, scope, arg_spans[0][0], arg_spans[0][1], models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    )
                ):
                    os_, oe = _strip_outer_parens(masked, arg_spans[1][0], arg_spans[1][1])
                    if os_ < oe and masked[os_] == "{" and masked[oe - 1] == "}":
                        cb = _find_matching_delim(masked, os_, "{", "}")
                        if cb == oe - 1:
                            all_vals_safe = True
                            for ps, pe in _split_top_level_spans(masked, os_ + 1, cb):
                                if masked[ps:pe].startswith("..."):
                                    all_vals_safe = False
                                    break
                                colon = _find_top_level_char(masked, ps, pe, ":")
                                vs, ve = _trim_span(masked, colon + 1, pe) if colon != -1 else (ps, pe)
                                if not _is_js_expr_safe(
                                    model, scope, vs, ve, models_by_file, visiting, hop,
                                    depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                                ):
                                    all_vals_safe = False
                                    break
                            if all_vals_safe:
                                return True

                if local_fn is not None:
                    return _is_func_call_result_safe(
                        model, local_fn, arg_spans, model, scope, models_by_file, visiting, hop,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    )
                if resolved_imp is not None:
                    return _is_func_call_result_safe(
                        resolved_imp[0], resolved_imp[1], arg_spans, model, scope, models_by_file, visiting, hop + 1,
                        depth=depth + 1, memo=memo, cycle_flag=sub_cycle,
                    )

        # Fail-closed on any unverified expression
        return False

    res = _eval()
    if sub_cycle[0] and cycle_flag is not None:
        cycle_flag[0] = True
    if res or not sub_cycle[0]:
        memo.expr_cache[mkey] = res
    return res


def _js_line_suppressed(model: _JsFileModel, lineno: int, sink_lineno: int) -> bool:
    """Return True if ``// frenck-ignore`` / ``/* frenck-ignore */`` suppresses FRENCK-STY-07."""
    for ln in (lineno, sink_lineno):
        for cmt in model.line_comments.get(ln, ()):
            if _comment_suppresses_rule(cmt, "FRENCK-STY-07"):
                return True
    return False


def _narrow_scope_to_offset(scope: _JsScope, offset: int) -> _JsScope:
    """Descend into the innermost block child scope containing ``offset``."""
    cur = scope
    while True:
        nxt: _JsScope | None = None
        for child in cur.children:
            if child.span_start <= offset <= child.span_end:
                nxt = child
                break
        if nxt is None:
            return cur
        cur = nxt


def _find_inner_enclosing_func(scope: _JsScope, offset: int) -> _JsFuncDef | None:
    """Return the innermost local or nested callback function in ``scope`` (and child blocks) containing ``offset``."""
    best: _JsFuncDef | None = None

    def _visit(sc: _JsScope) -> None:
        nonlocal best
        for cand in (*sc.local_funcs.values(), *sc.nested_funcs):
            if cand.body_start <= offset <= cand.body_end:
                if best is None or (cand.body_end - cand.body_start) < (best.body_end - best.body_start):
                    best = cand
        for child in sc.children:
            if child.span_start <= offset <= child.span_end:
                _visit(child)

    _visit(scope)
    return best


def _find_enclosing_method_or_func(
    model: _JsFileModel, offset: int
) -> tuple[_JsFuncDef | None, _JsScope]:
    """Return ``(enclosing_fn, scope)`` for character ``offset``, descending into nested callbacks."""
    best: _JsFuncDef | None = None
    all_fns: list[_JsFuncDef] = [*model.funcs.values(), *model.top_scope.nested_funcs]
    for _, _, cls_map in model.class_methods:
        all_fns.extend(cls_map.values())
    for fn in all_fns:
        if fn.body_start <= offset <= fn.body_end:
            if best is None or (fn.body_end - fn.body_start) < (best.body_end - best.body_start):
                best = fn
    if best is None:
        cur_scope = _narrow_scope_to_offset(model.top_scope, offset)
        inner = _find_inner_enclosing_func(model.top_scope, offset)
        if inner is None:
            return None, cur_scope
        best = inner
    cur_fn = best
    cur_scope = (
        _JsScope(parent=cur_fn.owner_scope or model.top_scope, span_start=cur_fn.body_start, span_end=cur_fn.body_end)
        if cur_fn.is_expr_body
        else _build_js_scope(
            model.raw,
            model.masked,
            cur_fn.body_start,
            cur_fn.body_end,
            file_name=model.file_name,
            parent=cur_fn.owner_scope or model.top_scope,
        )
    )
    # Descend through nested arrow/anonymous/local functions (e.g. `addEventListener`, `.forEach`)
    seen_starts: set[int] = {cur_fn.body_start}
    while True:
        inner = _find_inner_enclosing_func(cur_scope, offset)
        if inner is None or inner.body_start in seen_starts:
            break
        seen_starts.add(inner.body_start)
        # Taint outer function's params before entering the nested callback
        for pname in _param_slot_local_names(cur_fn._param_slots):
            if pname not in cur_scope.safe_params:
                cur_scope.tainted_vars.add(pname)
            if pname not in cur_scope.safe_fn_params and pname not in cur_scope.escaper_params:
                cur_scope.local_funcs.pop(pname, None)
        parent_block = _narrow_scope_to_offset(cur_scope, inner.body_start)
        cur_fn = inner
        cur_scope = (
            _JsScope(parent=parent_block, span_start=cur_fn.body_start, span_end=cur_fn.body_end)
            if cur_fn.is_expr_body
            else _build_js_scope(
                model.raw,
                model.masked,
                cur_fn.body_start,
                cur_fn.body_end,
                file_name=model.file_name,
                parent=parent_block,
            )
        )
    return cur_fn, cur_scope


def _resolve_verified_caller_params(
    model: _JsFileModel,
    fn: _JsFuncDef,
    fn_scope: _JsScope,
    models_by_file: Mapping[str, _JsFileModel],
    *,
    has_sibling_context: bool = False,
) -> None:
    """Propagate verified safe defaults / caller-supplied args (e.g. ``_openDialog({ subtitleHtml })``, ``render({ empty })``)."""
    if not fn.is_method:
        return
    slots = fn._param_slots or []
    if len(slots) != 1 or slots[0].kind != "object":
        return
    obj_slot = slots[0]
    if not fn.name or fn.name.startswith("<"):
        return

    # 1. Check ALL same-file member calls (`this.render(...)` AND `w.render(...)`)!
    same_pat = re.compile(rf"\.{re.escape(fn.name)}(?:\?\.)?\s*\(")
    same_file_calls = [
        m for m in same_pat.finditer(model.masked) if m.end() != fn.params_start
    ]
    # 2. Check sibling callers for public methods (e.g. `this._busMonitor.render({ container, entry, t, empty })`)
    sibling_calls: list[tuple[_JsFileModel, re.Match[str]]] = []
    if not fn.name.startswith(("_", "#")) and len(models_by_file) > 1:
        sib_pat = re.compile(rf"\.{re.escape(fn.name)}(?:\?\.)?\s*\(")
        for sib_name, sib in models_by_file.items():
            if sib_name == model.file_name:
                continue
            for m in sib_pat.finditer(sib.masked):
                sibling_calls.append((sib, m))

    all_call_sites: list[tuple[_JsFileModel, int, int]] = []
    for m in same_file_calls:
        lp = m.end() - 1
        rp = _find_matching_delim(model.masked, lp, "(", ")")
        if rp != -1:
            all_call_sites.append((model, lp + 1, rp))
    for sib, m in sibling_calls:
        lp = m.end() - 1
        rp = _find_matching_delim(sib.masked, lp, "(", ")")
        if rp != -1:
            all_call_sites.append((sib, lp + 1, rp))
    if not all_call_sites:
        return

    # Pre-taint ALL destructured param names on `fn_scope` before evaluating any default expressions
    # so `{ a, b = a }` cannot resolve `a` to an outer `const a = "safe"` when `a` is unsafe.
    for _, lnm, _ in obj_slot.fields:
        if lnm:
            if lnm not in fn_scope.safe_params:
                fn_scope.tainted_vars.add(lnm)
            if lnm not in fn_scope.safe_fn_params and lnm not in fn_scope.escaper_params:
                fn_scope.local_funcs.pop(lnm, None)

    # Use an isolated memo during parameter resolution so `fn_scope` mutations cannot poison sink memos.
    param_memo = _JsEvalMemo(has_sibling_context=has_sibling_context)
    for prop_key, local_name, def_span in obj_slot.fields:
        if not prop_key or not local_name:
            continue
        default_is_safe = def_span is not None and _is_js_expr_safe(
            model, fn_scope, def_span[0], def_span[1], models_by_file, memo=param_memo
        )
        matched_any_obj_call = False
        all_safe_val = True
        all_safe_fn = True
        saw_fn_arg = False
        for c_model, args_s, args_e in all_call_sites:
            a_spans = _split_top_level_spans(c_model.masked, args_s, args_e)
            if len(a_spans) != 1:
                all_safe_val = False
                all_safe_fn = False
                continue
            parsed_obj = _parse_js_object_literal_keys(
                c_model.raw, c_model.masked, a_spans[0][0], a_spans[0][1]
            )
            if parsed_obj is None:
                all_safe_val = False
                all_safe_fn = False
                continue
            matched_any_obj_call = True
            passed_keys, spread_tainted, has_spread = parsed_obj
            if prop_key in spread_tainted:
                all_safe_val = False
                all_safe_fn = False
                continue
            if prop_key not in passed_keys:
                if has_spread or not default_is_safe:
                    all_safe_val = False
                all_safe_fn = False
                continue
            vs, ve = passed_keys[prop_key]
            c_fn, c_scope = _find_enclosing_method_or_func(c_model, vs)
            if c_fn is not None:
                for pname in _param_slot_local_names(c_fn._param_slots):
                    if pname not in c_scope.safe_params:
                        c_scope.tainted_vars.add(pname)
                    if pname not in c_scope.safe_fn_params and pname not in c_scope.escaper_params:
                        c_scope.local_funcs.pop(pname, None)
            c_scope = _narrow_scope_to_offset(c_scope, vs)
            if not _is_js_expr_safe(c_model, c_scope, vs, ve, models_by_file, memo=param_memo):
                all_safe_val = False
            cb_fn = _parse_arrow_or_func_expr(c_model.raw, c_model.masked, vs, ve, local_name, c_model.file_name, c_scope)
            if cb_fn is not None and _is_func_call_result_safe(
                c_model,
                cb_fn,
                [],
                c_model,
                c_scope,
                models_by_file,
                frozenset(),
                0,
                bind_defaults_for_missing_args=False,
                memo=param_memo,
            ):
                saw_fn_arg = True
            else:
                all_safe_fn = False

        if matched_any_obj_call:
            if all_safe_val:
                fn_scope.tainted_vars.discard(local_name)
                fn_scope.safe_params.add(local_name)
                fn_scope.uid = next(_JS_SCOPE_UID)
            if saw_fn_arg and all_safe_fn:
                fn_scope.safe_fn_params.add(local_name)
                fn_scope.uid = next(_JS_SCOPE_UID)
    fn_scope.uid = next(_JS_SCOPE_UID)


def _audit_js_sink_expr(
    rel_path: str,
    model: _JsFileModel,
    scope: _JsScope,
    expr_s: int,
    expr_e: int,
    sink_pos: int,
    sink_label: str,
    models_by_file: Mapping[str, _JsFileModel],
    findings: list[Finding],
    memo: _JsEvalMemo | None = None,
) -> None:
    """Audit a single JS HTML sink argument/RHS and emit precise FRENCK-STY-07 findings."""
    s, e = _strip_outer_parens(model.masked, expr_s, expr_e)
    if s >= e:
        return
    sink_line = _js_offset_to_line(model.line_starts, sink_pos)

    # If the entire sink RHS is a single template literal, report each unsafe `${...}` on its own line
    if model.masked[s] == "`" and model.masked[e - 1] == "`":
        parsed = _extract_masked_template_interpolations(model.masked, s)
        if parsed is not None and parsed[1] == e:
            for is_, ie in parsed[0]:
                if not _is_js_expr_safe(model, scope, is_, ie, models_by_file, memo=memo):
                    interp_line = _js_offset_to_line(model.line_starts, is_)
                    if not _js_line_suppressed(model, interp_line, sink_line):
                        expr_preview = " ".join(model.raw[is_:ie].strip().splitlines())
                        if len(expr_preview) > 100:
                            expr_preview = expr_preview[:97] + "..."
                        findings.append(
                            Finding(
                                rule="FRENCK-STY-07",
                                path=rel_path,
                                line=interp_line,
                                message=(
                                    f"Unescaped interpolation `${{{expr_preview}}}` in `{sink_label}` sink; "
                                    "wrap with `escapeHtml(...)` / `this._escapeHtml(...)` or use `.textContent`"
                                ),
                            )
                        )
            return

    if not _is_js_expr_safe(model, scope, s, e, models_by_file, memo=memo):
        expr_line = _js_offset_to_line(model.line_starts, sink_pos)
        if not _js_line_suppressed(model, expr_line, sink_line):
            rhs_preview = " ".join(model.raw[s:e].strip().splitlines())
            if len(rhs_preview) > 100:
                rhs_preview = rhs_preview[:97] + "..."
            findings.append(
                Finding(
                    rule="FRENCK-STY-07",
                    path=rel_path,
                    line=expr_line,
                    message=(
                        f"Unverified expression `{rhs_preview}` passed to `{sink_label}` HTML sink; "
                        "escape dynamic content with `escapeHtml(...)` or use `.textContent`"
                    ),
                )
            )


_JS_MODEL_CACHE: dict[tuple[str, int, int], _JsFileModel] = {}


def _get_cached_js_model(file_name: str, raw_text: str) -> _JsFileModel:
    key = (file_name, len(raw_text), hash(raw_text))
    cached = _JS_MODEL_CACHE.get(key)
    if cached is not None and cached.raw == raw_text:
        return cached
    if len(_JS_MODEL_CACHE) > 256:
        _JS_MODEL_CACHE.clear()
    built = _build_js_file_model(file_name, raw_text)
    _JS_MODEL_CACHE[key] = built
    return built


def audit_js_source(
    rel_path: str,
    raw_text: str,
    *,
    sibling_sources: Mapping[str, str] | None = None,
) -> list[Finding]:
    """Lexed, fail-closed JS HTML-sink XSS audit with 1-hop helper resolution (FRENCK-STY-07)."""
    findings: list[Finding] = []
    if not raw_text:
        return findings

    file_name = Path(rel_path).name
    model = _get_cached_js_model(file_name, raw_text)
    models_by_file: dict[str, _JsFileModel] = {file_name: model}
    if sibling_sources:
        for sib_name, sib_text in sibling_sources.items():
            if sib_name != file_name and sib_text:
                models_by_file[sib_name] = _get_cached_js_model(sib_name, sib_text)

    # Collect ONLY exact `.innerHTML = <param>` sink positions for delegated local / exported wrappers
    # (never entire function bodies, so other sinks in the same wrapper are still audited!).
    delegated_sink_positions: set[int] = set()
    for _p_idx, positions in model.local_sink_wrappers.values():
        delegated_sink_positions.update(positions)
    local_exported_wrapper_calls: dict[str, int] = {}
    for w_name, (w_p_idx, positions) in model.exported_sink_wrappers.items():
        w_fn = model.funcs.get(w_name)
        w_decl_lp = (w_fn.params_start - 1) if w_fn is not None else -1
        has_local_call = any(
            (m.end() - 1) != w_decl_lp
            for m in re.finditer(rf"(?<![.\w$]){re.escape(w_name)}(?:\?\.)?\s*\(", model.masked)
        )
        if has_local_call:
            delegated_sink_positions.update(positions)
            local_exported_wrapper_calls[w_name] = w_p_idx
        if len(models_by_file) > 1:
            for sib_name, sib in models_by_file.items():
                if sib_name == file_name:
                    continue
                found_sib = False
                for local_alias, (imp_file, imp_orig) in sib.imports_named.items():
                    imp_model = models_by_file.get(imp_file)
                    resolved = (
                        _resolve_exported_sink_wrapper(imp_model, imp_orig, models_by_file)
                        if imp_model is not None
                        else None
                    )
                    if (
                        resolved is not None
                        and resolved[0].file_name == file_name
                        and resolved[1] == w_name
                        and re.search(rf"(?<![.\w$]){re.escape(local_alias)}(?:\?\.)?\s*\(", sib.masked) is not None
                    ):
                        delegated_sink_positions.update(positions)
                        found_sib = True
                        break
                if found_sib:
                    break
                for ns_alias, imp_file in sib.imports_ns.items():
                    imp_model = models_by_file.get(imp_file)
                    resolved = (
                        _resolve_exported_sink_wrapper(imp_model, w_name, models_by_file)
                        if imp_model is not None
                        else None
                    )
                    if (
                        resolved is not None
                        and resolved[0].file_name == file_name
                        and resolved[1] == w_name
                        and re.search(
                            rf"(?<![.\w$]){re.escape(ns_alias)}\.{re.escape(w_name)}(?:\?\.)?\s*\(",
                            sib.masked,
                        )
                        is not None
                    ):
                        delegated_sink_positions.update(positions)
                        break

    # Cache per-function scopes (including verified caller-propagated params)
    scope_cache: dict[int, _JsScope] = {}
    eval_memo = _JsEvalMemo(has_sibling_context=sibling_sources is not None)

    def _scope_for(offset: int) -> _JsScope:
        fn, base_scope = _find_enclosing_method_or_func(model, offset)
        if fn is None:
            return _narrow_scope_to_offset(model.top_scope, offset)
        cached = scope_cache.get(fn.body_start)
        if cached is None:
            _resolve_verified_caller_params(
                model,
                fn,
                base_scope,
                models_by_file,
                has_sibling_context=sibling_sources is not None,
            )
            for pname in _param_slot_local_names(fn._param_slots):
                if pname not in base_scope.safe_params:
                    base_scope.tainted_vars.add(pname)
            scope_cache[fn.body_start] = base_scope
            cached = base_scope
        return _narrow_scope_to_offset(cached, offset)

    # 1. Audit `.innerHTML` / `.outerHTML` with `=`, `+=`, `||=`, `??=`, `&&=`
    html_prop_re = re.compile(r"\.(innerHTML|outerHTML)\s*(?<![=!<>])(\+=|\|\|=|\?\?=|&&=|=)(?!=)\s*")
    for m in html_prop_re.finditer(model.masked):
        pos = m.start()
        rhs_start = m.end()
        prop_name = m.group(1)
        # Skip ONLY the exact delegated `.innerHTML = <param>` sink position (not other sinks in the same function)
        if pos in delegated_sink_positions:
            continue
        rhs_end = _extract_js_expr_end(model.masked, rhs_start, stop_at_comma=True)
        _audit_js_sink_expr(
            rel_path,
            model,
            _scope_for(pos),
            rhs_start,
            rhs_end,
            pos,
            f".{prop_name}",
            models_by_file,
            findings,
            eval_memo,
        )

    # 2. Audit `.insertAdjacentHTML(position, html)` & `.insertAdjacentHTML?.(...)` (2nd argument)
    for m in re.finditer(r"\.insertAdjacentHTML(?:\?\.)?\s*\(", model.masked):
        lp = m.end() - 1
        rp = _find_matching_delim(model.masked, lp, "(", ")")
        if rp == -1:
            continue
        args = _split_top_level_spans(model.masked, lp + 1, rp)
        if len(args) >= 2:
            _audit_js_sink_expr(
                rel_path,
                model,
                _scope_for(m.start()),
                args[1][0],
                args[1][1],
                m.start(),
                ".insertAdjacentHTML",
                models_by_file,
                findings,
                eval_memo,
            )

    # 3. Audit `document.write(...)` / `document.writeln(...)` (+ optional `?.(`) (all arguments)
    for m in re.finditer(r"\bdocument\.(write(?:ln)?)(?:\?\.)?\s*\(", model.masked):
        lp = m.end() - 1
        rp = _find_matching_delim(model.masked, lp, "(", ")")
        if rp == -1:
            continue
        for arg_s, arg_e in _split_top_level_spans(model.masked, lp + 1, rp):
            _audit_js_sink_expr(
                rel_path,
                model,
                _scope_for(m.start()),
                arg_s,
                arg_e,
                m.start(),
                f"document.{m.group(1)}",
                models_by_file,
                findings,
                eval_memo,
            )

    # 4. Audit `.setHTMLUnsafe(html)` & `.setHTMLUnsafe?.(html)` (1st argument)
    for m in re.finditer(r"\.setHTMLUnsafe(?:\?\.)?\s*\(", model.masked):
        lp = m.end() - 1
        rp = _find_matching_delim(model.masked, lp, "(", ")")
        if rp == -1:
            continue
        args = _split_top_level_spans(model.masked, lp + 1, rp)
        if args:
            _audit_js_sink_expr(
                rel_path,
                model,
                _scope_for(m.start()),
                args[0][0],
                args[0][1],
                m.start(),
                ".setHTMLUnsafe",
                models_by_file,
                findings,
                eval_memo,
            )

    # 5a. Audit local method sink-wrapper call sites (e.g. `this._showBanner(cls, html)`)
    local_wrapper_arg_idx: dict[str, int] = {
        w_name: p_idx for w_name, (p_idx, _positions) in model.local_sink_wrappers.items()
    }
    # Always audit known HTML-banner sink `this._showBanner(cls, html)` even when inherited/omitted
    if "_showBanner" not in local_wrapper_arg_idx and "_showBanner" not in model.methods:
        local_wrapper_arg_idx["_showBanner"] = 1
    for w_name, p_idx in local_wrapper_arg_idx.items():
        for m in re.finditer(rf"\bthis\.{re.escape(w_name)}(?:\?\.)?\s*\(", model.masked):
            lp = m.end() - 1
            rp = _find_matching_delim(model.masked, lp, "(", ")")
            if rp == -1:
                continue
            args = _split_top_level_spans(model.masked, lp + 1, rp)
            if p_idx < len(args):
                _audit_js_sink_expr(
                    rel_path,
                    model,
                    _scope_for(m.start()),
                    args[p_idx][0],
                    args[p_idx][1],
                    args[p_idx][0],
                    f"this.{w_name}(...)",
                    models_by_file,
                    findings,
                    eval_memo,
                )

    # 5b. Audit same-file calls to locally defined exported sink wrappers (e.g. `morph(el, raw)` inside `morph.js`)
    for w_name, p_idx in local_exported_wrapper_calls.items():
        w_fn = model.funcs.get(w_name)
        w_decl_lp = (w_fn.params_start - 1) if w_fn is not None else -1
        for m in re.finditer(rf"(?<![.\w$]){re.escape(w_name)}(?:\?\.)?\s*\(", model.masked):
            lp = m.end() - 1
            if lp == w_decl_lp:
                continue
            rp = _find_matching_delim(model.masked, lp, "(", ")")
            if rp == -1:
                continue
            args = _split_top_level_spans(model.masked, lp + 1, rp)
            if p_idx < len(args):
                _audit_js_sink_expr(
                    rel_path,
                    model,
                    _scope_for(m.start()),
                    args[p_idx][0],
                    args[p_idx][1],
                    args[p_idx][0],
                    f"{w_name}(...)",
                    models_by_file,
                    findings,
                    eval_memo,
                )

    # 6a. Audit imported sibling sink-wrapper call sites (named imports, aliases & re-exports)
    for local_name, (sib_name, orig_name) in model.imports_named.items():
        sib = models_by_file.get(sib_name)
        resolved_w = (
            _resolve_exported_sink_wrapper(sib, orig_name, models_by_file)
            if sib is not None
            else None
        )
        if resolved_w is None:
            continue
        p_idx = resolved_w[2]
        for m in re.finditer(rf"(?<![.\w$]){re.escape(local_name)}(?:\?\.)?\s*\(", model.masked):
            lp = m.end() - 1
            rp = _find_matching_delim(model.masked, lp, "(", ")")
            if rp == -1:
                continue
            args = _split_top_level_spans(model.masked, lp + 1, rp)
            if p_idx < len(args):
                _audit_js_sink_expr(
                    rel_path,
                    model,
                    _scope_for(m.start()),
                    args[p_idx][0],
                    args[p_idx][1],
                    args[p_idx][0],
                    f"{local_name}(...)",
                    models_by_file,
                    findings,
                    eval_memo,
                )

    # 6b. Audit namespace-imported sink-wrapper call sites (`import * as dom from ...; dom.morph(el, raw)`)
    for ns_alias, sib_name in model.imports_ns.items():
        sib = models_by_file.get(sib_name)
        if sib is None:
            continue
        ns_candidates: set[str] = set(sib.exported_sink_wrappers) | set(sib.reexports)
        for exp_name in sorted(ns_candidates):
            resolved_w = _resolve_exported_sink_wrapper(sib, exp_name, models_by_file)
            if resolved_w is None:
                continue
            p_idx = resolved_w[2]
            for m in re.finditer(
                rf"(?<![.\w$]){re.escape(ns_alias)}\.{re.escape(exp_name)}(?:\?\.)?\s*\(",
                model.masked,
            ):
                lp = m.end() - 1
                rp = _find_matching_delim(model.masked, lp, "(", ")")
                if rp == -1:
                    continue
                args = _split_top_level_spans(model.masked, lp + 1, rp)
                if p_idx < len(args):
                    _audit_js_sink_expr(
                        rel_path,
                        model,
                        _scope_for(m.start()),
                        args[p_idx][0],
                        args[p_idx][1],
                        args[p_idx][0],
                        f"{ns_alias}.{exp_name}(...)",
                        models_by_file,
                        findings,
                        eval_memo,
                    )

    return _dedupe_findings(findings)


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


def _safe_read_text(path: Path) -> str | None:
    """Read UTF-8 text from ``path``, returning ``None`` on OS or UTF-8 decode errors."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _audit_test_file_batch(items: Sequence[tuple[str, Path]]) -> list[Finding]:
    """Read and audit a slice of test files (top-level worker for fork pool)."""
    out: list[Finding] = []
    for rel, path in items:
        source = _safe_read_text(path)
        if source is None:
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

    # On single-threaded Linux runs (CLI / CI), overlap test-file auditing in forked workers
    # while the main process audits component/JSON/YAML/JS files (never forks on macOS/Windows
    # or when multithreaded).
    test_futures: list[Any] = []
    pool_ctx: ProcessPoolExecutor | None = None
    use_fork_pool = (
        sys.platform.startswith("linux")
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
        strings_data: dict[str, Any] | None = None
        if strings_path.is_file():
            raw_str = _safe_read_text(strings_path)
            if raw_str is not None:
                strings_raw = raw_str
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
            raw_ic = _safe_read_text(icons_path)
            if raw_ic is not None:
                try:
                    loaded_ic = json.loads(raw_ic)
                    if isinstance(loaded_ic, dict):
                        icons_data = loaded_ic
                except json.JSONDecodeError:
                    pass

        services_raw = ""
        services_data: dict[str, Any] = {}
        if services_path.is_file():
            raw_svc = _safe_read_text(services_path)
            if raw_svc is not None:
                services_raw = raw_svc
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
        if strings_data is not None:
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
                    strings_data if strings_data is not None else {},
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
                texts = list(tpool.map(_safe_read_text, read_paths))
            contents = {
                path: text
                for path, text in zip(read_paths, texts, strict=True)
                if text is not None
            }

        if comp_py_files:
            code_index = RepoCodeIndex()
            parsed_comp: list[tuple[str, str, ast.Module | None]] = []
            for py_file in comp_py_files:
                source = contents.get(py_file)
                if source is None:
                    continue
                rel = py_file.relative_to(repo_root).as_posix()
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

        # 4. Frontend JS files (group by directory so 1-hop ES imports & sink wrappers resolve)
        js_by_dir: dict[Path, dict[str, str]] = defaultdict(dict)
        for js_file in js_files:
            js_src = contents.get(js_file)
            if js_src is not None:
                js_by_dir[js_file.parent][js_file.name] = js_src
        for js_file in js_files:
            js_src = contents.get(js_file)
            if js_src is None:
                continue
            rel = js_file.relative_to(repo_root).as_posix()
            findings.extend(
                audit_js_source(
                    rel,
                    js_src,
                    sibling_sources=js_by_dir[js_file.parent],
                )
            )

        # 5. Blueprints YAML files
        for bp_file in bp_files:
            bp_src = contents.get(bp_file)
            if bp_src is None:
                continue
            rel = bp_file.relative_to(repo_root).as_posix()
            findings.extend(audit_blueprint_yaml(rel, bp_src))

        # 6. Test Python files
        if use_fork_pool:
            for fut in test_futures:
                findings.extend(fut.result())
        else:
            for py_file in test_py_files:
                test_src = contents.get(py_file)
                if test_src is None:
                    continue
                rel = py_file.relative_to(repo_root).as_posix()
                findings.extend(audit_python_source(rel, test_src))
    finally:
        if pool_ctx is not None:
            pool_ctx.shutdown(wait=True)

    findings.sort(key=lambda f: (f.rule, f.path, f.line, f.message))
    return _dedupe_findings(findings)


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
    for f in _dedupe_findings(findings):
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
    for f in _dedupe_findings(findings):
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


def _resolve_ruff_cmd() -> list[str] | None:
    """Return the command prefix to invoke Ruff, preferring ``sys.executable -m ruff``."""
    try:
        probe = subprocess.run(
            [sys.executable, "-m", "ruff", "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if probe.returncode == 0:
            return [sys.executable, "-m", "ruff"]
    except OSError:
        pass
    ruff_bin = shutil.which("ruff")
    if ruff_bin:
        return [ruff_bin]
    return None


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

    ruff_prefix = _resolve_ruff_cmd()
    if ruff_prefix is None:
        if require_ruff:
            return False, "ruff is required (--require-ruff) but not installed in this environment"
        return True, "ruff not installed; skipped"

    cmd = [*ruff_prefix, "check", *targets]
    res = subprocess.run(
        cmd,
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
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

    result.diff_violations = _dedupe_findings(result.diff_violations)
    result.commit_violations = _dedupe_findings(result.commit_violations)
    result.warnings = _dedupe_findings(result.warnings)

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
        for f in _dedupe_findings(all_errors)[:30]:
            lines.append(f"- {_format_markdown_inline_code(f.format_text())}")
        lines.append("")
    return "\n".join(lines)


def _format_markdown_inline_code(text: str) -> str:
    """Collapse newlines and fence backticks safely for Markdown inline code spans."""
    collapsed = " ".join(text.splitlines())
    max_run = 0
    cur_run = 0
    for ch in collapsed:
        if ch == "`":
            cur_run += 1
            if cur_run > max_run:
                max_run = cur_run
        else:
            cur_run = 0
    fence = "`" * (max_run + 1)
    if collapsed.startswith("`") or collapsed.endswith("`") or (
        collapsed.startswith(" ") and collapsed.endswith(" ") and collapsed.strip()
    ):
        return f"{fence} {collapsed} {fence}"
    return f"{fence}{collapsed}{fence}"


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
