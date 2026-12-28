#!/usr/bin/env python3
"""Verify ReDoS safety and Python <-> JavaScript scrub-regex parity.

Runs two zero-dependency stdlib-only gates across ``custom_components/myhome/``:

1. **Python <-> JS scrub-regex parity**:
   Extracts every shared OpenWebNet scrub regex constant from
   ``custom_components/myhome/trace_recorder.py`` and
   ``custom_components/myhome/frontend/panel/panel-bus-monitor-view.js`` and
   asserts exact pattern and semantic flag parity (as well as zero unmapped
   ``EXPORT_*_RE`` constants in the panel JS).

2. **Repo-wide ReDoS static + dynamic detector**:
   - Scans every regex literal in ``custom_components/myhome/**/*.py`` (Python
     AST for ``re.compile(...)`` and ``re.<fn>(...)``) and
     ``custom_components/myhome/frontend/**/*.js`` (ECMAScript lexical scanner
     for ``/pattern/flags`` literals and literal ``new RegExp(...)`` calls).
   - Statically inspects each parsed ``re._parser`` AST for exponential
     catastrophic-backtracking constructs:
       * ``nested-quantifier``: undelimited nested variable-length quantifiers
         (star-height >= 2, e.g. ``(a+)+``).
       * ``adjacent-overlapping-quantifiers-in-loop``: adjacent variable-length
         quantifiers with overlapping character sets inside an outer repeated
         group (e.g. ``-[0-9]+(?:[0-9]|#(?!#))*`` inside ``{2,}`` — the exact
         bug class fixed in PR #1183).
       * ``overlapping-alternation-in-loop``: alternation branches inside an
         unbounded quantifier that can match ambiguous/overlapping strings
         (e.g. ``(?:[0-9]|\\d)+``, ``(?:a|aa)+``).
   - Runs a fast AST-guided adversarial timing probe (progressive pump lengths
     with early cutoff) to catch runtime superlinear blowups in Python ``re``.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import re._parser as rp
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

REPO_ROOT = Path(__file__).resolve().parent.parent
INTEGRATION_DIR = REPO_ROOT / "custom_components" / "myhome"
FRONTEND_DIR = INTEGRATION_DIR / "frontend"
TRACE_RECORDER_REL = Path("custom_components/myhome/trace_recorder.py")
PANEL_BUS_VIEW_REL = Path("custom_components/myhome/frontend/panel/panel-bus-monitor-view.js")

RE_CALL_NAMES = frozenset(
    {"compile", "search", "match", "fullmatch", "split", "findall", "finditer", "sub", "subn"}
)

# Exact Python <-> JS mirrored scrub regex constants:
# (python_constant_name, js_constant_name, expect_js_global_flag)
SCRUB_REGEX_PARITY_MAP: tuple[tuple[str, str, bool], ...] = (
    ("_FRAME_TOKEN_RE", "EXPORT_FRAME_TOKEN_RE", True),
    ("_ASCII_BUS_FRAME_RE", "EXPORT_ASCII_BUS_FRAME_RE", False),
    ("_AUTH_NEGOTIATION_FRAME_RE", "EXPORT_AUTH_NEGOTIATION_RE", False),
    ("_OPEN_AUTH_FRAME_RE", "EXPORT_OPEN_AUTH_RE", False),
    ("_HMAC_PROOF_FRAME_RE", "EXPORT_HMAC_PROOF_RE", False),
    ("_WHO5_CODE_PARAM_RE", "EXPORT_WHO5_CODE_PARAM_RE", False),
    ("_WHO13_NET_RE", "EXPORT_WHO13_NET_RE", False),
    ("_WHO13_HOSTNAME_RE", "EXPORT_WHO13_HOSTNAME_RE", False),
    ("_WHO10XX_MAC_RE", "EXPORT_WHO10XX_MAC_RE", False),
    ("_WHO10XX_DEVID_PARAM_RE", "EXPORT_WHO10XX_DEVID_PARAM_RE", False),
    ("_WHO10XX_DEVID_DIM_RE", "EXPORT_WHO10XX_DEVID_DIM_RE", False),
    ("_RDS_TEXT_RE", "EXPORT_RDS_TEXT_RE", False),
    ("_TRUNCATED_SENSITIVE_RE", "EXPORT_TRUNCATED_SENSITIVE_RE", True),
)

_PY_FLAG_MAP: dict[str, int] = {
    "A": re.ASCII,
    "ASCII": re.ASCII,
    "I": re.IGNORECASE,
    "IGNORECASE": re.IGNORECASE,
    "M": re.MULTILINE,
    "MULTILINE": re.MULTILINE,
    "S": re.DOTALL,
    "DOTALL": re.DOTALL,
    "X": re.VERBOSE,
    "VERBOSE": re.VERBOSE,
    "U": re.UNICODE,
    "UNICODE": re.UNICODE,
}

# 129-bit character-set mask: bits 0..127 represent ASCII codepoints, bit 128 represents non-ASCII.
_ASCII_ALL = (1 << 128) - 1
_NON_ASCII = 1 << 128
_ALL_CHARS = (1 << 129) - 1


def _mask_from_chars(chars: str) -> int:
    mask = 0
    for ch in chars:
        code = ord(ch)
        mask |= (1 << code) if code < 128 else _NON_ASCII
    return mask


def _mask_from_range(lo: int, hi: int) -> int:
    if hi < lo:
        return 0
    mask = 0
    if lo < 128:
        top = min(hi, 127)
        count = top - lo + 1
        mask |= ((1 << count) - 1) << lo
    if hi >= 128:
        mask |= _NON_ASCII
    return mask


_DIGIT_ASCII = _mask_from_range(ord("0"), ord("9"))
_SPACE_ASCII = _mask_from_chars(" \t\n\r\f\v")
_WORD_ASCII = (
    _mask_from_range(ord("a"), ord("z"))
    | _mask_from_range(ord("A"), ord("Z"))
    | _DIGIT_ASCII
    | _mask_from_chars("_")
)
_NEWLINE_MASK = 1 << ord("\n")
_UPPER_A_Z = _mask_from_range(ord("A"), ord("Z"))
_LOWER_A_Z = _mask_from_range(ord("a"), ord("z"))

# Threshold above which an outer quantifier can exhibit exponential blowup.
_EXP_REPEAT_THRESHOLD = 10

# Default per-probe CPU-time ceiling (ms) and confirm-on-breach sample count.
DEFAULT_DYNAMIC_TIMEOUT_MS = 25.0
DEFAULT_DYNAMIC_CONFIRM_RUNS = 3

_JS_EXPR_KEYWORDS = frozenset(
    {
        "return",
        "case",
        "throw",
        "else",
        "do",
        "in",
        "instanceof",
        "typeof",
        "void",
        "delete",
        "new",
        "await",
        "yield",
        "of",
    }
)
_JS_COND_KEYWORDS = frozenset({"if", "while", "for", "with"})
_JS_PREV_REGEX_PUNCT = frozenset((*list("([{,;:=?!~&|^+-%<>"), "=>", "..."))

_JS_UNICODE_CODEPOINT_RE = re.compile(r"\\u\{([0-9a-fA-F]+)\}")


@dataclass(frozen=True)
class RegexEntry:
    """A regex literal extracted from Python or JavaScript source."""

    file: Path
    line: int
    language: Literal["python", "javascript"]
    pattern: str
    flags: int = 0
    js_flags: str = ""
    name: str | None = None
    source_kind: str = ""


@dataclass(frozen=True)
class SafetyFinding:
    """A static or dynamic ReDoS vulnerability finding."""

    file: str
    line: int
    language: str
    name: str | None
    pattern: str
    rule: str
    detail: str


@dataclass(frozen=True)
class ParityFinding:
    """A Python <-> JS scrub regex drift or flag-mismatch finding."""

    py_name: str
    js_name: str
    detail: str


def _eval_string_expr(node: ast.AST, constants: dict[str, str]) -> str | None:
    """Evaluate a static string/bytes AST expression (including simple constant f-strings)."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            return node.value
        if isinstance(node.value, bytes):
            return node.value.decode("latin-1")
        return None
    if isinstance(node, ast.Name) and node.id in constants:
        return constants[node.id]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_string_expr(node.left, constants)
        right = _eval_string_expr(node.right, constants)
        if left is not None and right is not None:
            return left + right
        return None
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for val in node.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                parts.append(val.value)
            elif isinstance(val, ast.FormattedValue) and val.format_spec is None:
                resolved = _eval_string_expr(val.value, constants)
                if resolved is None:
                    return None
                parts.append(resolved)
            else:
                return None
        return "".join(parts)
    return None


def _eval_re_flags(node: ast.AST | None) -> int:
    """Evaluate a static ``re.<FLAG>`` expression to an int bitmask."""
    if node is None:
        return 0
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return int(node.value)
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "re"
    ):
        return _PY_FLAG_MAP.get(node.attr, 0)
    if isinstance(node, ast.Name):
        return _PY_FLAG_MAP.get(node.id, 0)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _eval_re_flags(node.left) | _eval_re_flags(node.right)
    return 0


def _extract_flags_from_re_call(call: ast.Call, func_name: str) -> int:
    """Extract regex flags from positional or keyword arguments of a ``re.<fn>`` call."""
    for kw in call.keywords:
        if kw.arg == "flags":
            return _eval_re_flags(kw.value)
    pos_map = {
        "compile": 1,
        "search": 2,
        "match": 2,
        "fullmatch": 2,
        "findall": 2,
        "finditer": 2,
        "split": 3,
        "sub": 4,
        "subn": 4,
    }
    idx = pos_map.get(func_name)
    if idx is not None and len(call.args) > idx:
        return _eval_re_flags(call.args[idx])
    return 0


def extract_python_regexes(path: Path) -> list[RegexEntry]:
    """Extract all static regex literals from a Python source file using ``ast``."""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, str(path))

    str_constants: dict[str, str] = {}
    assigned_calls: dict[int, str] = {}
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            target_name = stmt.targets[0].id
            val_str = _eval_string_expr(stmt.value, str_constants)
            if val_str is not None:
                str_constants[target_name] = val_str
            elif isinstance(stmt.value, ast.Call):
                assigned_calls[id(stmt.value)] = target_name
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.value is not None
        ):
            target_name = stmt.target.id
            val_str = _eval_string_expr(stmt.value, str_constants)
            if val_str is not None:
                str_constants[target_name] = val_str
            elif isinstance(stmt.value, ast.Call):
                assigned_calls[id(stmt.value)] = target_name

    imported_re_funcs: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "re":
            for alias in node.names:
                if alias.name in RE_CALL_NAMES:
                    imported_re_funcs[alias.asname or alias.name] = alias.name

    entries: list[RegexEntry] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func_name: str | None = None
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "re"
            and node.func.attr in RE_CALL_NAMES
        ):
            func_name = node.func.attr
        elif isinstance(node.func, ast.Name) and node.func.id in imported_re_funcs:
            func_name = imported_re_funcs[node.func.id]

        if func_name is None:
            continue

        pattern = _eval_string_expr(node.args[0], str_constants)
        if pattern is None:
            continue

        flags = _extract_flags_from_re_call(node, func_name)
        entries.append(
            RegexEntry(
                file=path,
                line=node.lineno,
                language="python",
                pattern=pattern,
                flags=flags,
                name=assigned_calls.get(id(node)),
                source_kind=f"re.{func_name}",
            )
        )

    entries.sort(key=lambda e: (e.line, e.pattern))
    return entries


def _js_flags_to_python(js_flags: str) -> int:
    """Translate JS RegExp flags to Python ``re`` flags."""
    py_flags = 0
    if "i" in js_flags:
        py_flags |= re.IGNORECASE
    if "m" in js_flags:
        py_flags |= re.MULTILINE
    if "s" in js_flags:
        py_flags |= re.DOTALL
    return py_flags


def _unescape_js_regex_slashes(pattern: str) -> str:
    """Convert JS regex-literal escaped slashes ``\\/`` to ``/`` without touching ``\\\\/``."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern[i] == "\\" and i + 1 < n:
            nxt = pattern[i + 1]
            if nxt == "/":
                out.append("/")
            else:
                out.append(pattern[i : i + 2])
            i += 2
        else:
            out.append(pattern[i])
            i += 1
    return "".join(out)


def _decode_js_string_literal(raw_inner: str) -> str:
    """Decode common JS string literal escape sequences for ``new RegExp(...)``."""
    out: list[str] = []
    i = 0
    n = len(raw_inner)
    simple = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", "'": "'", '"': '"'}
    while i < n:
        ch = raw_inner[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw_inner[i + 1]
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def extract_js_regexes(path: Path) -> list[RegexEntry]:
    """Extract all regex literals and literal ``new RegExp(...)`` calls from a JS file."""
    src = path.read_text(encoding="utf-8")
    n = len(src)
    i = 0
    line = 1
    entries: list[RegexEntry] = []

    last_kind = "start"
    last_val = ""
    prev_id: str | None = None
    after_assign = False
    paren_is_cond: list[bool] = []
    template_brace_stack: list[int] = []

    def advance_lines(chunk: str) -> None:
        nonlocal line
        line += chunk.count("\n")

    def peek_next_non_ws(pos: int) -> str:
        while pos < n and src[pos] in " \t\r\n\f\v":
            pos += 1
        return src[pos] if pos < n else ""

    def skip_template_chunk() -> None:
        nonlocal i, line, last_kind, last_val
        while i < n:
            ch = src[i]
            if ch == "\\":
                if i + 1 < n and src[i + 1] == "\n":
                    line += 1
                i += 2
                continue
            if ch == "`":
                i += 1
                last_kind, last_val = "str", "`"
                return
            if ch == "$" and i + 1 < n and src[i + 1] == "{":
                i += 2
                template_brace_stack.append(0)
                last_kind, last_val = "punct", "{"
                return
            if ch == "\n":
                line += 1
            i += 1

    def read_js_string(start: int) -> tuple[str, int, int] | None:
        """Read a single/double-quoted JS string starting at ``start``."""
        if start >= n or src[start] not in ("'", '"'):
            return None
        quote = src[start]
        pos = start + 1
        lines_added = 0
        while pos < n:
            c = src[pos]
            if c == "\\":
                if pos + 1 < n and src[pos + 1] == "\n":
                    lines_added += 1
                pos += 2
                continue
            if c == quote:
                return _decode_js_string_literal(src[start + 1 : pos]), pos + 1, lines_added
            if c == "\n":
                lines_added += 1
            pos += 1
        return None

    while i < n:
        ch = src[i]
        if ch in " \t\r\f\v":
            i += 1
            continue
        if ch == "\n":
            line += 1
            i += 1
            continue
        # Line comment
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            end = src.find("\n", i + 2)
            i = n if end == -1 else end
            continue
        # Block comment
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            end = src.find("*/", i + 2)
            if end == -1:
                advance_lines(src[i:])
                break
            advance_lines(src[i : end + 2])
            i = end + 2
            continue
        # String literal
        if ch in ("'", '"'):
            parsed_str = read_js_string(i)
            if parsed_str is None:
                break
            _, end_pos, added = parsed_str
            line += added
            i = end_pos
            last_kind, last_val = "str", ch
            after_assign = False
            continue
        # Template literal
        if ch == "`":
            i += 1
            after_assign = False
            skip_template_chunk()
            continue
        # Closing brace of template ${...}
        if ch == "}" and template_brace_stack and template_brace_stack[-1] == 0:
            template_brace_stack.pop()
            i += 1
            skip_template_chunk()
            continue
        # Regex literal vs division
        if ch == "/":
            can_be_regex = (
                last_kind == "start"
                or (last_kind == "kw" and last_val in _JS_EXPR_KEYWORDS)
                or (last_kind == "punct" and last_val in _JS_PREV_REGEX_PUNCT)
                or last_kind == "cond_rparen"
            )
            if can_be_regex:
                start_line = line
                j = i + 1
                in_class = False
                closed = False
                while j < n:
                    c = src[j]
                    if c == "\\":
                        j += 2
                        continue
                    if c == "\n":
                        break
                    if c == "[":
                        in_class = True
                    elif c == "]":
                        in_class = False
                    elif c == "/" and not in_class:
                        closed = True
                        break
                    j += 1
                if closed:
                    raw_pat = src[i + 1 : j]
                    k = j + 1
                    while k < n and src[k].isalpha():
                        k += 1
                    js_flags = src[j + 1 : k]
                    const_name = prev_id if (after_assign and peek_next_non_ws(k) != ".") else None
                    entries.append(
                        RegexEntry(
                            file=path,
                            line=start_line,
                            language="javascript",
                            pattern=raw_pat,
                            flags=_js_flags_to_python(js_flags),
                            js_flags=js_flags,
                            name=const_name,
                            source_kind="js-literal",
                        )
                    )
                    i = k
                    last_kind, last_val = "regex", ""
                    after_assign = False
                    continue
            if i + 1 < n and src[i + 1] == "=":
                i += 2
                last_kind, last_val = "punct", "="
            else:
                i += 1
                last_kind, last_val = "punct", "/"
            after_assign = False
            continue
        # Identifiers & keywords (including literal `RegExp("...", "flags")`)
        if ch.isalpha() or ch in ("_", "$"):
            j = i + 1
            while j < n and (src[j].isalnum() or src[j] in ("_", "$")):
                j += 1
            word = src[i:j]
            if word == "RegExp":
                k = j
                while k < n and src[k] in " \t\r\n":
                    k += 1
                if k < n and src[k] == "(":
                    arg_pos = k + 1
                    while arg_pos < n and src[arg_pos] in " \t\r\n":
                        arg_pos += 1
                    first_arg = read_js_string(arg_pos)
                    if first_arg is not None:
                        pat_str, after_first, _ = first_arg
                        flag_str = ""
                        scan = after_first
                        while scan < n and src[scan] in " \t\r\n":
                            scan += 1
                        if scan < n and src[scan] == ",":
                            scan += 1
                            while scan < n and src[scan] in " \t\r\n":
                                scan += 1
                            second_arg = read_js_string(scan)
                            if second_arg is not None:
                                flag_str, scan, _ = second_arg
                                while scan < n and src[scan] in " \t\r\n":
                                    scan += 1
                        if scan < n and src[scan] == ")":
                            const_name = (
                                prev_id
                                if (after_assign and peek_next_non_ws(scan + 1) != ".")
                                else None
                            )
                            entries.append(
                                RegexEntry(
                                    file=path,
                                    line=line,
                                    language="javascript",
                                    pattern=pat_str,
                                    flags=_js_flags_to_python(flag_str),
                                    js_flags=flag_str,
                                    name=const_name,
                                    source_kind="js-RegExp",
                                )
                            )
            i = j
            if word in _JS_EXPR_KEYWORDS or word in _JS_COND_KEYWORDS:
                last_kind, last_val = "kw", word
                # Preserve `after_assign` across `const FOO = new RegExp(...)`.
                after_assign = after_assign and word == "new"
            else:
                last_kind, last_val = "id", word
                prev_id = word
                after_assign = False
            continue
        # Numbers
        if ch.isdigit():
            j = i + 1
            while j < n and (src[j].isalnum() or src[j] in (".", "_")):
                j += 1
            i = j
            last_kind, last_val = "num", ""
            after_assign = False
            continue
        # Multi-character punctuators
        if src[i : i + 2] == "=>":
            i += 2
            last_kind, last_val = "punct", "=>"
            after_assign = False
            continue
        if src[i : i + 2] in ("++", "--"):
            last_val = src[i : i + 2]
            i += 2
            last_kind = "punct"
            after_assign = False
            continue
        if src[i : i + 3] in ("===", "!==", "..."):
            tok = src[i : i + 3]
            i += 3
            last_kind, last_val = "punct", "=" if tok in ("===", "!==") else tok
            after_assign = False
            continue
        if src[i : i + 2] in ("==", "!=", "<=", ">=", "&&", "||", "??", "+=", "-=", "*=", "%="):
            tok = src[i : i + 2]
            i += 2
            last_kind, last_val = "punct", tok[-1]
            after_assign = False
            continue
        # Single-character punctuators
        if ch == "(":
            paren_is_cond.append(last_kind == "kw" and last_val in _JS_COND_KEYWORDS)
            last_kind, last_val = "punct", "("
            after_assign = False
        elif ch == ")":
            is_cond = paren_is_cond.pop() if paren_is_cond else False
            last_kind, last_val = ("cond_rparen" if is_cond else "punct"), ")"
            after_assign = False
        elif ch == "{":
            if template_brace_stack:
                template_brace_stack[-1] += 1
            last_kind, last_val = "punct", "{"
            after_assign = False
        elif ch == "}":
            if template_brace_stack:
                template_brace_stack[-1] -= 1
            last_kind, last_val = "punct", "}"
            after_assign = False
        elif ch == "=":
            after_assign = last_kind == "id"
            last_kind, last_val = "punct", "="
        else:
            last_kind, last_val = "punct", ch
            after_assign = False
        i += 1

    return entries


def normalize_js_pattern_for_python(pattern: str) -> str:
    """Translate JS-only regex escapes so Python ``re._parser`` can analyze the AST."""
    normalized = _unescape_js_regex_slashes(pattern)
    normalized = _JS_UNICODE_CODEPOINT_RE.sub(
        lambda m: chr(int(m.group(1), 16)) if int(m.group(1), 16) <= 0x10FFFF else "u",
        normalized,
    )
    out: list[str] = []
    i = 0
    n = len(normalized)
    in_class = False
    while i < n:
        ch = normalized[i]
        if ch == "\\" and i + 1 < n:
            if normalized[i + 1] in ("p", "P") and i + 2 < n and normalized[i + 2] == "{":
                end_brace = normalized.find("}", i + 3)
                if end_brace != -1:
                    is_neg = normalized[i + 1] == "P"
                    if in_class:
                        out.append("0-9" if is_neg else "A-Za-z")
                    else:
                        out.append("[^A-Za-z]" if is_neg else "[A-Za-z]")
                    i = end_brace + 1
                    continue
            out.append(normalized[i : i + 2])
            i += 2
            continue
        if ch == "[" and not in_class:
            in_class = True
        elif ch == "]" and in_class:
            in_class = False
        out.append(ch)
        i += 1
    return "".join(out)


def _fold_case_mask(mask: int, ignorecase: bool) -> int:
    if not ignorecase:
        return mask
    upper_bits = mask & _UPPER_A_Z
    lower_bits = mask & _LOWER_A_Z
    return mask | (upper_bits << 32) | (lower_bits >> 32)


def _category_mask(cat: object, ascii_only: bool) -> int:
    extra = 0 if ascii_only else _NON_ASCII
    if cat == rp.CATEGORY_DIGIT:
        return _DIGIT_ASCII | extra
    if cat == rp.CATEGORY_NOT_DIGIT:
        return _ALL_CHARS ^ _DIGIT_ASCII
    if cat == rp.CATEGORY_SPACE:
        return _SPACE_ASCII | extra
    if cat == rp.CATEGORY_NOT_SPACE:
        return _ALL_CHARS ^ _SPACE_ASCII
    if cat == rp.CATEGORY_WORD:
        return _WORD_ASCII | extra
    if cat == rp.CATEGORY_NOT_WORD:
        return _ALL_CHARS ^ _WORD_ASCII
    if cat == rp.CATEGORY_LINEBREAK:
        return _NEWLINE_MASK
    if cat == rp.CATEGORY_NOT_LINEBREAK:
        return _ALL_CHARS ^ _NEWLINE_MASK
    return _ALL_CHARS


def _in_mask(items: Sequence[tuple[object, object]], flags: int) -> int:
    ascii_only = bool(flags & re.ASCII)
    ignorecase = bool(flags & re.IGNORECASE)
    negate = False
    mask = 0
    for op, av in items:
        if op == rp.NEGATE:
            negate = True
        elif op == rp.LITERAL:
            code = int(av)  # type: ignore[arg-type]
            mask |= (1 << code) if code < 128 else _NON_ASCII
        elif op == rp.RANGE:
            lo, hi = av  # type: ignore[misc]
            mask |= _mask_from_range(int(lo), int(hi))
        elif op == rp.CATEGORY:
            mask |= _category_mask(av, ascii_only)
        else:
            mask |= _ALL_CHARS
    mask = _fold_case_mask(mask, ignorecase)
    return (_ALL_CHARS ^ mask) if negate else mask


def _atom_mask(op: object, av: object, flags: int) -> int | None:
    """Return the character bitmask if ``(op, av)`` is a single-character consuming atom."""
    ignorecase = bool(flags & re.IGNORECASE)
    if op == rp.LITERAL:
        code = int(av)  # type: ignore[arg-type]
        m = (1 << code) if code < 128 else _NON_ASCII
        return _fold_case_mask(m, ignorecase)
    if op == rp.NOT_LITERAL:
        code = int(av)  # type: ignore[arg-type]
        m = (1 << code) if code < 128 else _NON_ASCII
        return _ALL_CHARS ^ _fold_case_mask(m, ignorecase)
    if op == rp.ANY:
        return _ALL_CHARS if (flags & re.DOTALL) else (_ALL_CHARS ^ _NEWLINE_MASK)
    if op == rp.IN:
        return _in_mask(av, flags)  # type: ignore[arg-type]
    return None


def _is_zero_width(op: object) -> bool:
    return op in (rp.AT, rp.ASSERT, rp.ASSERT_NOT)


def _effective_flags(base_flags: int, add_flags: int, del_flags: int) -> int:
    return (base_flags | add_flags) & ~del_flags


def _is_nullable_node(op: object, av: object) -> bool:
    if _is_zero_width(op):
        return True
    if op in (rp.LITERAL, rp.NOT_LITERAL, rp.ANY, rp.IN):
        return False
    if op in (rp.MAX_REPEAT, rp.MIN_REPEAT, rp.POSSESSIVE_REPEAT):
        mn, _mx, sub = av  # type: ignore[misc]
        return mn == 0 or _is_nullable_seq(sub)
    if op == rp.ATOMIC_GROUP:
        return _is_nullable_seq(av)  # type: ignore[arg-type]
    if op == rp.SUBPATTERN:
        return _is_nullable_seq(av[3])  # type: ignore[index]
    if op == rp.BRANCH:
        return any(_is_nullable_seq(br) for br in av[1])  # type: ignore[index]
    if op == rp.GROUPREF:
        return True
    if op == rp.GROUPREF_EXISTS:
        _, yes_branch, no_branch = av  # type: ignore[misc]
        return _is_nullable_seq(yes_branch) or (no_branch is None or _is_nullable_seq(no_branch))
    return False


def _is_nullable_seq(seq: Sequence[tuple[object, object]]) -> bool:
    return all(_is_nullable_node(op, av) for op, av in seq)


def _first_chars_node(op: object, av: object, flags: int) -> int:
    atom = _atom_mask(op, av, flags)
    if atom is not None:
        return atom
    if _is_zero_width(op):
        return 0
    if op in (rp.MAX_REPEAT, rp.MIN_REPEAT, rp.POSSESSIVE_REPEAT):
        _mn, mx, sub = av  # type: ignore[misc]
        return _first_chars_seq(sub, flags) if mx > 0 else 0
    if op == rp.ATOMIC_GROUP:
        return _first_chars_seq(av, flags)  # type: ignore[arg-type]
    if op == rp.SUBPATTERN:
        _, add_f, del_f, sub = av  # type: ignore[misc]
        return _first_chars_seq(sub, _effective_flags(flags, add_f, del_f))
    if op == rp.BRANCH:
        mask = 0
        for br in av[1]:  # type: ignore[index]
            mask |= _first_chars_seq(br, flags)
        return mask
    if op == rp.GROUPREF:
        return _ALL_CHARS
    if op == rp.GROUPREF_EXISTS:
        _, yes_b, no_b = av  # type: ignore[misc]
        return _first_chars_seq(yes_b, flags) | (_first_chars_seq(no_b, flags) if no_b else 0)
    return _ALL_CHARS


def _first_chars_seq(seq: Sequence[tuple[object, object]], flags: int) -> int:
    mask = 0
    lookahead_constraint: int | None = None
    for op, av in seq:
        if op == rp.ASSERT:
            direction, sub = av  # type: ignore[misc]
            if direction == 1:
                la_first = _first_chars_seq(sub, flags)
                if la_first:
                    lookahead_constraint = (
                        la_first
                        if lookahead_constraint is None
                        else (lookahead_constraint & la_first)
                    )
            continue
        if _is_zero_width(op):
            continue
        node_first = _first_chars_node(op, av, flags)
        if lookahead_constraint is not None:
            node_first &= lookahead_constraint
            lookahead_constraint = None
        mask |= node_first
        if not _is_nullable_node(op, av):
            break
    return mask


def _last_chars_node(op: object, av: object, flags: int) -> int:
    atom = _atom_mask(op, av, flags)
    if atom is not None:
        return atom
    if _is_zero_width(op):
        return 0
    if op in (rp.MAX_REPEAT, rp.MIN_REPEAT, rp.POSSESSIVE_REPEAT):
        _mn, mx, sub = av  # type: ignore[misc]
        return _last_chars_seq(sub, flags) if mx > 0 else 0
    if op == rp.ATOMIC_GROUP:
        return _last_chars_seq(av, flags)  # type: ignore[arg-type]
    if op == rp.SUBPATTERN:
        _, add_f, del_f, sub = av  # type: ignore[misc]
        return _last_chars_seq(sub, _effective_flags(flags, add_f, del_f))
    if op == rp.BRANCH:
        mask = 0
        for br in av[1]:  # type: ignore[index]
            mask |= _last_chars_seq(br, flags)
        return mask
    if op == rp.GROUPREF:
        return _ALL_CHARS
    if op == rp.GROUPREF_EXISTS:
        _, yes_b, no_b = av  # type: ignore[misc]
        return _last_chars_seq(yes_b, flags) | (_last_chars_seq(no_b, flags) if no_b else 0)
    return _ALL_CHARS


def _last_chars_seq(seq: Sequence[tuple[object, object]], flags: int) -> int:
    mask = 0
    for op, av in reversed(seq):
        if _is_zero_width(op):
            continue
        mask |= _last_chars_node(op, av, flags)
        if not _is_nullable_node(op, av):
            break
    return mask


def _all_chars_node(op: object, av: object, flags: int) -> int:
    atom = _atom_mask(op, av, flags)
    if atom is not None:
        return atom
    if _is_zero_width(op):
        return 0
    if op in (rp.MAX_REPEAT, rp.MIN_REPEAT, rp.POSSESSIVE_REPEAT):
        _mn, mx, sub = av  # type: ignore[misc]
        return _all_chars_seq(sub, flags) if mx > 0 else 0
    if op == rp.ATOMIC_GROUP:
        return _all_chars_seq(av, flags)  # type: ignore[arg-type]
    if op == rp.SUBPATTERN:
        _, add_f, del_f, sub = av  # type: ignore[misc]
        return _all_chars_seq(sub, _effective_flags(flags, add_f, del_f))
    if op == rp.BRANCH:
        mask = 0
        for br in av[1]:  # type: ignore[index]
            mask |= _all_chars_seq(br, flags)
        return mask
    if op == rp.GROUPREF:
        return _ALL_CHARS
    if op == rp.GROUPREF_EXISTS:
        _, yes_b, no_b = av  # type: ignore[misc]
        return _all_chars_seq(yes_b, flags) | (_all_chars_seq(no_b, flags) if no_b else 0)
    return _ALL_CHARS


def _all_chars_seq(seq: Sequence[tuple[object, object]], flags: int) -> int:
    mask = 0
    for op, av in seq:
        mask |= _all_chars_node(op, av, flags)
    return mask


def _is_exp_repeat(mn: int, mx: int) -> bool:
    """Return True if quantifier ``(mn, mx)`` can repeat enough times for exponential blowup."""
    return (mx == rp.MAXREPEAT or mx >= _EXP_REPEAT_THRESHOLD) and mx > mn


def _is_variable_repeat(mn: int, mx: int) -> bool:
    """Return True if quantifier ``(mn, mx)`` can match variable repeat counts."""
    return mx == rp.MAXREPEAT or mx > mn


def _unwrap_single_subpattern(
    seq: Sequence[tuple[object, object]], flags: int
) -> tuple[Sequence[tuple[object, object]], int]:
    """Unwrap nested single-element ``SUBPATTERN`` wrappers."""
    cur_seq = seq
    cur_flags = flags
    while len(cur_seq) == 1 and cur_seq[0][0] == rp.SUBPATTERN:
        _, add_f, del_f, sub = cur_seq[0][1]  # type: ignore[misc]
        cur_flags = _effective_flags(cur_flags, add_f, del_f)
        cur_seq = sub
    return cur_seq, cur_flags


def _is_nullable_only(seq: Sequence[tuple[object, object]]) -> bool:
    return all(_is_zero_width(op) for op, _av in seq)


def _contains_variable_repeat(seq: Sequence[tuple[object, object]]) -> bool:
    for op, av in seq:
        if op in (rp.MAX_REPEAT, rp.MIN_REPEAT):
            mn, mx, sub = av  # type: ignore[misc]
            if _is_variable_repeat(mn, mx) and not _is_nullable_only(sub):
                return True
            if _contains_variable_repeat(sub):
                return True
        elif op == rp.SUBPATTERN:
            if _contains_variable_repeat(av[3]):  # type: ignore[index]
                return True
        elif op == rp.BRANCH:
            if any(_contains_variable_repeat(br) for br in av[1]):  # type: ignore[index]
                return True
    return False


def _is_delimited_sequence(seq: Sequence[tuple[object, object]], flags: int) -> bool:
    """Return True if a loop body has a mandatory leading or trailing synchronizing delimiter."""
    unwrapped, cur_flags = _unwrap_single_subpattern(seq, flags)
    if len(unwrapped) == 1 and unwrapped[0][0] == rp.BRANCH:
        branches = unwrapped[0][1][1]  # type: ignore[index]
        return all(_is_delimited_sequence(br, cur_flags) for br in branches)

    non_zw = [(op, av) for op, av in unwrapped if not _is_zero_width(op)]
    if len(non_zw) < 2:
        return False

    first_op, first_av = non_zw[0]
    lead_mask = _atom_mask(first_op, first_av, cur_flags)
    if lead_mask is not None and lead_mask != 0:
        rest_mask = _all_chars_seq(non_zw[1:], cur_flags)
        if (lead_mask & rest_mask) == 0:
            return True

    last_op, last_av = non_zw[-1]
    trail_mask = _atom_mask(last_op, last_av, cur_flags)
    if trail_mask is not None and trail_mask != 0:
        prev_mask = _all_chars_seq(non_zw[:-1], cur_flags)
        if (trail_mask & prev_mask) == 0:
            return True

    return False


def _trailing_var_quant_chars(op: object, av: object, flags: int) -> int:
    """Character mask of the tail of ``(op, av)`` if it ends with a variable-length quantifier."""
    if op in (rp.MAX_REPEAT, rp.MIN_REPEAT):
        mn, mx, sub = av  # type: ignore[misc]
        if _is_variable_repeat(mn, mx) and (mx == rp.MAXREPEAT or mx >= 2):
            return _last_chars_seq(sub, flags)
        return _trailing_var_quant_chars_seq(sub, flags)
    if op == rp.SUBPATTERN:
        _, add_f, del_f, sub = av  # type: ignore[misc]
        return _trailing_var_quant_chars_seq(sub, _effective_flags(flags, add_f, del_f))
    if op == rp.BRANCH:
        mask = 0
        for br in av[1]:  # type: ignore[index]
            mask |= _trailing_var_quant_chars_seq(br, flags)
        return mask
    return 0


def _trailing_var_quant_chars_seq(seq: Sequence[tuple[object, object]], flags: int) -> int:
    mask = 0
    for op, av in reversed(seq):
        if _is_zero_width(op):
            continue
        mask |= _trailing_var_quant_chars(op, av, flags)
        if not _is_nullable_node(op, av):
            break
    return mask


def _leading_var_quant_chars(op: object, av: object, flags: int) -> int:
    """Character mask of the head of ``(op, av)`` if it starts with a variable-length quantifier."""
    if op in (rp.MAX_REPEAT, rp.MIN_REPEAT):
        mn, mx, sub = av  # type: ignore[misc]
        if _is_variable_repeat(mn, mx) and (mx == rp.MAXREPEAT or mx >= 2):
            return _first_chars_seq(sub, flags)
        return _leading_var_quant_chars_seq(sub, flags)
    if op == rp.SUBPATTERN:
        _, add_f, del_f, sub = av  # type: ignore[misc]
        return _leading_var_quant_chars_seq(sub, _effective_flags(flags, add_f, del_f))
    if op == rp.BRANCH:
        mask = 0
        for br in av[1]:  # type: ignore[index]
            mask |= _leading_var_quant_chars_seq(br, flags)
        return mask
    return 0


def _leading_var_quant_chars_seq(seq: Sequence[tuple[object, object]], flags: int) -> int:
    mask = 0
    for op, av in seq:
        if _is_zero_width(op):
            continue
        mask |= _leading_var_quant_chars(op, av, flags)
        if not _is_nullable_node(op, av):
            break
    return mask


def _branch_step_masks(seq: Sequence[tuple[object, object]], flags: int) -> list[int] | None:
    """Return a finite sequence of character-set masks for a simple fixed-length branch, or None."""
    steps: list[int] = []
    for op, av in seq:
        if _is_zero_width(op):
            continue
        atom = _atom_mask(op, av, flags)
        if atom is not None:
            steps.append(atom)
            continue
        if op == rp.SUBPATTERN:
            _, add_f, del_f, sub = av  # type: ignore[misc]
            sub_steps = _branch_step_masks(sub, _effective_flags(flags, add_f, del_f))
            if sub_steps is None:
                return None
            steps.extend(sub_steps)
            continue
        if op in (rp.MAX_REPEAT, rp.MIN_REPEAT):
            mn, mx, sub = av  # type: ignore[misc]
            if mn == mx and mn <= 8:
                sub_steps = _branch_step_masks(sub, flags)
                if sub_steps is None:
                    return None
                for _ in range(mn):
                    steps.extend(sub_steps)
                continue
        return None
    return steps


def _branches_overlap_in_loop(
    branches: Sequence[Sequence[tuple[object, object]]], flags: int
) -> bool:
    """Return True if two branches inside an unbounded loop can match ambiguously."""
    branch_firsts = [_first_chars_seq(br, flags) for br in branches]
    loop_first = 0
    for bf in branch_firsts:
        loop_first |= bf

    for i in range(len(branches)):
        for j in range(i + 1, len(branches)):
            if (branch_firsts[i] & branch_firsts[j]) == 0:
                continue
            steps_i = _branch_step_masks(branches[i], flags)
            steps_j = _branch_step_masks(branches[j], flags)
            if steps_i is None or steps_j is None:
                return True
            if not steps_i or not steps_j:
                return True
            common_len = min(len(steps_i), len(steps_j))
            if not all((steps_i[k] & steps_j[k]) != 0 for k in range(common_len)):
                continue
            if len(steps_i) == len(steps_j):
                return True
            longer = steps_i if len(steps_i) > len(steps_j) else steps_j
            suffix = longer[common_len:]
            if all((s & loop_first) != 0 for s in suffix):
                return True
    return False


def _pick_char_from_mask(mask: int) -> str:
    """Pick a deterministic readable character from a 129-bit character mask."""
    preferred = "0a*#- :_.A"
    for ch in preferred:
        if mask & (1 << ord(ch)):
            return ch
    for code in range(33, 127):
        if mask & (1 << code):
            return chr(code)
    for code in range(0, 128):
        if mask & (1 << code):
            return chr(code)
    return "\u00e9"


def _check_adjacent_overlapping_in_seq(
    seq: Sequence[tuple[object, object]],
    flags: int,
    findings: list[tuple[str, str]],
) -> None:
    """Detect adjacent variable-length quantifiers with overlapping alphabets inside a loop."""
    n = len(seq)
    for i in range(n):
        op_i, av_i = seq[i]
        if _is_zero_width(op_i):
            continue
        tail_mask = _trailing_var_quant_chars(op_i, av_i, flags)
        if tail_mask == 0:
            continue
        for j in range(i + 1, n):
            op_j, av_j = seq[j]
            if not _is_zero_width(op_j):
                head_mask = _leading_var_quant_chars(op_j, av_j, flags)
                overlap = tail_mask & head_mask
                if overlap != 0:
                    sample = _pick_char_from_mask(overlap)
                    findings.append(
                        (
                            "adjacent-overlapping-quantifiers-in-loop",
                            f"adjacent variable-length quantifiers inside a repeated group "
                            f"overlap on character {sample!r} (exponential m^k backtracking)",
                        )
                    )
                    return
            if not _is_nullable_node(op_j, av_j):
                break


def _walk_static(
    seq: Sequence[tuple[object, object]],
    flags: int,
    *,
    in_outer_loop: bool,
    findings: list[tuple[str, str]],
) -> None:
    if in_outer_loop:
        _check_adjacent_overlapping_in_seq(seq, flags, findings)

    for op, av in seq:
        if op in (rp.MAX_REPEAT, rp.MIN_REPEAT):
            mn, mx, sub = av  # type: ignore[misc]
            is_exp = _is_exp_repeat(mn, mx)
            if is_exp:
                if _contains_variable_repeat(sub) and not _is_delimited_sequence(sub, flags):
                    findings.append(
                        (
                            "nested-quantifier",
                            f"undelimited nested variable-length quantifier inside repeat {{{mn}, "
                            f"{'inf' if mx == rp.MAXREPEAT else mx}}} (exponential backtracking)",
                        )
                    )

                unwrapped, inner_flags = _unwrap_single_subpattern(sub, flags)
                if len(unwrapped) == 1 and unwrapped[0][0] == rp.BRANCH:
                    branches = unwrapped[0][1][1]  # type: ignore[index]
                    if _branches_overlap_in_loop(branches, inner_flags):
                        findings.append(
                            (
                                "overlapping-alternation-in-loop",
                                "overlapping alternation branches inside an unbounded quantifier "
                                "(exponential backtracking)",
                            )
                        )

            _walk_static(
                sub,
                flags,
                in_outer_loop=in_outer_loop or is_exp,
                findings=findings,
            )
        elif op == rp.POSSESSIVE_REPEAT:
            _mn, _mx, sub = av  # type: ignore[misc]
            # Possessive repeat never backtracks its own iteration count, but still
            # backtracks internally while matching an iteration (e.g. `((a+)+)++`).
            _walk_static(sub, flags, in_outer_loop=False, findings=findings)
        elif op == rp.ATOMIC_GROUP:
            # Atomic group discards backtracking after succeeding, but internal
            # catastrophic subpatterns (e.g. `(?>(a+)+)`) still blow up inside it.
            _walk_static(av, flags, in_outer_loop=False, findings=findings)  # type: ignore[arg-type]
        elif op == rp.SUBPATTERN:
            _, add_f, del_f, sub = av  # type: ignore[misc]
            _walk_static(
                sub,
                _effective_flags(flags, add_f, del_f),
                in_outer_loop=in_outer_loop,
                findings=findings,
            )
        elif op == rp.BRANCH:
            for br in av[1]:  # type: ignore[index]
                _walk_static(br, flags, in_outer_loop=in_outer_loop, findings=findings)
        elif op in (rp.ASSERT, rp.ASSERT_NOT):
            _walk_static(av[1], flags, in_outer_loop=False, findings=findings)  # type: ignore[index]


def _split_top_level_alternations(body: str) -> list[str]:
    """Split a group body on unescaped top-level ``|`` (ignoring nested parens and ``[...]``)."""
    branches: list[str] = []
    start = 0
    depth = 0
    in_class = False
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            # Handle leading `]` or `^]` inside a character class.
            if i + 1 < n and body[i + 1] == "^":
                i += 2
            else:
                i += 1
            if i < n and body[i] == "]":
                i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "|" and depth == 0:
            branches.append(body[start:i])
            start = i + 1
        i += 1
    branches.append(body[start:])
    return branches


def _parse_trailing_quantifier(pattern: str, pos: int) -> tuple[int, int] | None:
    """If ``pattern[pos:]`` starts with a backtracking exponential quantifier, return ``(min, max)``."""
    n = len(pattern)
    if pos >= n:
        return None
    ch = pattern[pos]
    if ch == "*":
        if pos + 1 < n and pattern[pos + 1] == "+":
            return None  # Possessive `*+` does not backtrack
        return (0, int(rp.MAXREPEAT))
    if ch == "+":
        if pos + 1 < n and pattern[pos + 1] == "+":
            return None  # Possessive `++` does not backtrack
        return (1, int(rp.MAXREPEAT))
    if ch == "{":
        end = pattern.find("}", pos + 1)
        if end != -1:
            if end + 1 < n and pattern[end + 1] == "+":
                return None  # Possessive `{m,n}+` does not backtrack
            inner = pattern[pos + 1 : end]
            if "," in inner:
                lo_s, _, hi_s = inner.partition(",")
                if lo_s.isdigit() and (hi_s == "" or hi_s.isdigit()):
                    lo = int(lo_s)
                    hi = int(rp.MAXREPEAT) if hi_s == "" else int(hi_s)
                    if _is_exp_repeat(lo, hi):
                        return (lo, hi)
    return None


def _strip_group_header(group_inner: str, base_flags: int) -> tuple[str, int, bool]:
    """Strip ``(?:``, ``(?P<name>``, ``(?imsx:`` headers; return ``(body, flags, is_assertion)``."""
    if not group_inner.startswith("?"):
        return group_inner, base_flags, False
    if group_inner.startswith((":", ">")):
        return group_inner[1:], base_flags, False
    if group_inner.startswith(("=", "!", "<=", "<!", "#")):
        return "", base_flags, True
    if group_inner.startswith("P<"):
        gt = group_inner.find(">")
        return (group_inner[gt + 1 :], base_flags, False) if gt != -1 else ("", base_flags, True)
    if group_inner.startswith("P="):
        return "", base_flags, True
    # Inline scoped flags `(?imsx-imsx:...)`
    colon = group_inner.find(":")
    if colon != -1:
        flag_spec = group_inner[1:colon]
        add_s, _, del_s = flag_spec.partition("-")
        add_f = 0
        del_f = 0
        for c in add_s:
            add_f |= _PY_FLAG_MAP.get(c.upper(), 0)
        for c in del_s:
            del_f |= _PY_FLAG_MAP.get(c.upper(), 0)
        return group_inner[colon + 1 :], _effective_flags(base_flags, add_f, del_f), False
    return "", base_flags, True


def _check_source_repeated_alternations(
    pattern: str,
    flags: int,
    findings: list[tuple[str, str]],
) -> None:
    """Detect overlapping alternations inside quantified groups before ``re._parser`` folds them.

    Python's ``re._parser`` optimizes single-character alternations like
    ``(?:[0-9]|\\d)+`` into a single ``IN`` class and factors common prefixes
    like ``(?:a|aa)+`` into ``a(?:|a)``. Inspecting the raw group branches
    catches both classes reliably across Python and JS (V8) regex engines.
    """
    n = len(pattern)
    in_class = False
    stack: list[int] = []
    i = 0
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            if i + 1 < n and pattern[i + 1] == "^":
                i += 2
            else:
                i += 1
            if i < n and pattern[i] == "]":
                i += 1
            continue
        if ch == "(":
            stack.append(i)
        elif ch == ")" and stack:
            open_idx = stack.pop()
            quant = _parse_trailing_quantifier(pattern, i + 1)
            if quant is not None:
                body, group_flags, is_assertion = _strip_group_header(
                    pattern[open_idx + 1 : i], flags
                )
                if not is_assertion and "|" in body:
                    raw_branches = _split_top_level_alternations(body)
                    if len(raw_branches) >= 2:
                        parsed_branches = []
                        ok = True
                        for rb in raw_branches:
                            try:
                                parsed_branches.append(rp.parse(rb, group_flags))
                            except re.error:
                                ok = False
                                break
                        if ok and _branches_overlap_in_loop(parsed_branches, group_flags):
                            findings.append(
                                (
                                    "overlapping-alternation-in-loop",
                                    "overlapping alternation branches inside an unbounded quantifier "
                                    "(exponential backtracking)",
                                )
                            )
        i += 1


def analyze_regex_static(
    pattern: str,
    flags: int = 0,
    *,
    language: Literal["python", "javascript"] = "python",
) -> list[tuple[str, str]]:
    """Run static ``re._parser`` ReDoS analysis on ``pattern``."""
    parse_pattern = normalize_js_pattern_for_python(pattern) if language == "javascript" else pattern
    try:
        parsed = rp.parse(parse_pattern, flags)
    except re.error as err:
        return [("invalid-regex", f"failed to parse regex: {err}")]

    findings: list[tuple[str, str]] = []
    _walk_static(parsed, parsed.state.flags, in_outer_loop=False, findings=findings)
    _check_source_repeated_alternations(parse_pattern, parsed.state.flags, findings)
    return list(dict.fromkeys(findings))


def _sample_node(
    op: object,
    av: object,
    flags: int,
    *,
    take_optional: bool = False,
    skip_single_opt: bool = False,
    inner_repeat_count: int = 1,
) -> str:
    """Synthesize a short string matching ``(op, av)`` for dynamic ReDoS probing."""
    atom = _atom_mask(op, av, flags)
    if atom is not None:
        return _pick_char_from_mask(atom) if atom else ""
    if _is_zero_width(op):
        return ""
    if op in (rp.MAX_REPEAT, rp.MIN_REPEAT, rp.POSSESSIVE_REPEAT):
        mn, mx, sub = av  # type: ignore[misc]
        if mn == 0 and mx == 1 and skip_single_opt:
            return ""
        if mn == 0 and not take_optional:
            return ""
        count = max(
            mn,
            inner_repeat_count
            if (mx == rp.MAXREPEAT or mx >= inner_repeat_count)
            else min(mx, max(mn, 1)),
        )
        if count == 0 and take_optional and mx > 0:
            count = 1
        unit = _sample_seq(
            sub,
            flags,
            take_optional=take_optional,
            skip_single_opt=skip_single_opt,
            inner_repeat_count=inner_repeat_count,
        )
        return unit * min(count, 4)
    if op == rp.ATOMIC_GROUP:
        return _sample_seq(
            av,  # type: ignore[arg-type]
            flags,
            take_optional=take_optional,
            skip_single_opt=skip_single_opt,
            inner_repeat_count=inner_repeat_count,
        )
    if op == rp.SUBPATTERN:
        _, add_f, del_f, sub = av  # type: ignore[misc]
        return _sample_seq(
            sub,
            _effective_flags(flags, add_f, del_f),
            take_optional=take_optional,
            skip_single_opt=skip_single_opt,
            inner_repeat_count=inner_repeat_count,
        )
    if op == rp.BRANCH:
        branches = av[1]  # type: ignore[index]
        for br in branches:
            s = _sample_seq(
                br,
                flags,
                take_optional=take_optional,
                skip_single_opt=skip_single_opt,
                inner_repeat_count=inner_repeat_count,
            )
            if s:
                return s
        return ""
    return ""


def _sample_seq(
    seq: Sequence[tuple[object, object]],
    flags: int,
    *,
    take_optional: bool = False,
    skip_single_opt: bool = False,
    inner_repeat_count: int = 1,
) -> str:
    return "".join(
        _sample_node(
            op,
            av,
            flags,
            take_optional=take_optional,
            skip_single_opt=skip_single_opt,
            inner_repeat_count=inner_repeat_count,
        )
        for op, av in seq
    )


def _collect_pump_candidates(
    seq: Sequence[tuple[object, object]],
    flags: int,
    prefix: str,
    out: list[tuple[str, str]],
) -> None:
    """Collect ``(prefix, pump_unit)`` pairs targeting every unbounded quantifier in ``seq``."""
    running_prefix = prefix
    for op, av in seq:
        if op in (rp.MAX_REPEAT, rp.MIN_REPEAT):
            mn, mx, sub = av  # type: ignore[misc]
            if _is_exp_repeat(mn, mx):
                p_min = _sample_seq(sub, flags, take_optional=False, inner_repeat_count=1)
                if p_min:
                    out.append((running_prefix, p_min))
                # Variant 2: optional groups taken (1 char per inner quantifier) so adjacent
                # overlapping quantifiers inside a loop produce smooth 2^k growth (e.g. `*-00`).
                p_opt = _sample_seq(sub, flags, take_optional=True, inner_repeat_count=1)
                if p_opt and p_opt != p_min and not (len(p_min) == 1 and set(p_opt) == {p_min}):
                    out.append((running_prefix, p_opt))
                # Variant 3: optional `*` taken while single-item `?` skipped (exposes `\d+\.?\d*`).
                p_no_q = _sample_seq(
                    sub, flags, take_optional=True, skip_single_opt=True, inner_repeat_count=1
                )
                if p_no_q and p_no_q not in (p_min, p_opt) and not (len(p_min) == 1 and set(p_no_q) == {p_min}):
                    out.append((running_prefix, p_no_q))
                # Variant 4: inner repeat count 2 when body has multiple distinct characters,
                # skipping pure single-char repetitions that would jump 2^2 per step.
                p_amp = _sample_seq(sub, flags, take_optional=True, inner_repeat_count=2)
                if (
                    p_amp
                    and p_amp not in (p_min, p_opt, p_no_q)
                    and len(set(p_amp)) > 1
                ):
                    out.append((running_prefix, p_amp))
                unwrapped, inner_flags = _unwrap_single_subpattern(sub, flags)
                if len(unwrapped) == 1 and unwrapped[0][0] == rp.BRANCH:
                    branches = unwrapped[0][1][1]  # type: ignore[index]
                    for i in range(len(branches)):
                        for j in range(i + 1, len(branches)):
                            ov = _first_chars_seq(branches[i], inner_flags) & _first_chars_seq(
                                branches[j], inner_flags
                            )
                            if ov:
                                out.append((running_prefix, _pick_char_from_mask(ov)))
                _collect_pump_candidates(sub, flags, running_prefix, out)
            running_prefix += _sample_node(op, av, flags, take_optional=False, inner_repeat_count=1)
        elif op == rp.POSSESSIVE_REPEAT:
            _mn, _mx, sub = av  # type: ignore[misc]
            _collect_pump_candidates(sub, flags, running_prefix, out)
            running_prefix += _sample_node(op, av, flags, take_optional=False, inner_repeat_count=1)
        elif op == rp.ATOMIC_GROUP:
            _collect_pump_candidates(av, flags, running_prefix, out)  # type: ignore[arg-type]
            running_prefix += _sample_seq(
                av, flags, take_optional=False, inner_repeat_count=1  # type: ignore[arg-type]
            )
        elif op == rp.SUBPATTERN:
            _, add_f, del_f, sub = av  # type: ignore[misc]
            sub_flags = _effective_flags(flags, add_f, del_f)
            _collect_pump_candidates(sub, sub_flags, running_prefix, out)
            running_prefix += _sample_seq(sub, sub_flags, take_optional=False, inner_repeat_count=1)
        elif op == rp.BRANCH:
            for br in av[1]:  # type: ignore[index]
                _collect_pump_candidates(br, flags, running_prefix, out)
            running_prefix += _sample_node(op, av, flags, take_optional=False, inner_repeat_count=1)
        else:
            running_prefix += _sample_node(op, av, flags, take_optional=False, inner_repeat_count=1)


def _pick_non_matching_suffix(all_mask: int) -> str:
    """Pick a short suffix guaranteed to fail trailing anchors/delimiters."""
    outside = _ALL_CHARS ^ all_mask
    for ch in "!@~\x00\x01":
        if outside & (1 << ord(ch)):
            return ch
    return "!\x00"


def _measure_cpu_ms(fn: Callable[[str], object], text: str) -> float:
    """Measure process CPU time in milliseconds for a single regex call (immune to OS preemption)."""
    t0 = time.process_time()
    fn(text)
    return (time.process_time() - t0) * 1000.0


def probe_regex_dynamic(
    pattern: str,
    flags: int = 0,
    *,
    language: Literal["python", "javascript"] = "python",
    time_limit_ms: float = DEFAULT_DYNAMIC_TIMEOUT_MS,
    confirm_runs: int = DEFAULT_DYNAMIC_CONFIRM_RUNS,
) -> list[tuple[str, str]]:
    """Run a fast progressive AST-guided adversarial CPU-time probe in Python ``re``.

    Uses ``time.process_time()`` (immune to OS scheduling preemption / VM steal)
    and confirms any breach across ``confirm_runs`` runs (failing only when
    ``min(samples) >= time_limit_ms``) so concurrent CPU load never flakes CI.
    """
    parse_pattern = normalize_js_pattern_for_python(pattern) if language == "javascript" else pattern
    try:
        parsed = rp.parse(parse_pattern, flags)
        compiled = re.compile(parse_pattern, flags)
    except re.error as err:
        return [("invalid-regex", f"failed to compile regex: {err}")]

    all_mask = _all_chars_seq(parsed, parsed.state.flags)
    suffix = _pick_non_matching_suffix(all_mask)

    raw_candidates: list[tuple[str, str]] = []
    _collect_pump_candidates(parsed, parsed.state.flags, "", raw_candidates)

    if "*" in parse_pattern or "##" in parse_pattern:
        raw_candidates.extend(
            [
                ("*1", "*-00"),
                ("*8", "*-00"),
                ("*#2", "*-00"),
                ("*98*", " " * 4),
            ]
        )

    candidates = list(dict.fromkeys(raw_candidates))
    runs = max(1, confirm_runs)

    for prefix, pump in candidates:
        if not pump:
            continue
        # Step k smoothly by +1 (capped at k=26 and total length <= 200) so exponential
        # growth crosses `time_limit_ms` cleanly without ever jumping into multi-second hangs.
        max_k = min(26, max(8, (200 - len(prefix)) // max(len(pump), 1)))
        for k in range(4, max_k + 1):
            attack = f"{prefix}{pump * k}{suffix}"
            for mode, fn in (("search", compiled.search), ("fullmatch", compiled.fullmatch)):
                elapsed_ms = _measure_cpu_ms(fn, attack)
                if elapsed_ms >= time_limit_ms:
                    samples = [elapsed_ms]
                    for _ in range(runs - 1):
                        samples.append(_measure_cpu_ms(fn, attack))
                    min_ms = min(samples)
                    if min_ms >= time_limit_ms:
                        rounded = [round(s, 1) for s in samples]
                        return [
                            (
                                "dynamic-redos-timeout",
                                f"{mode}() took min={min_ms:.1f} ms across {len(samples)} runs "
                                f"(samples={rounded}, limit={time_limit_ms:.0f} ms) on "
                                f"adversarial input len={len(attack)} "
                                f"(prefix={prefix!r}, pump={pump!r}*{k}, suffix={suffix!r})",
                            )
                        ]
    return []


def check_scrub_regex_parity(
    trace_recorder_path: Path,
    panel_bus_view_path: Path,
) -> list[ParityFinding]:
    """Verify exact pattern and semantic flag parity between Python and JS scrub regexes."""
    findings: list[ParityFinding] = []
    py_entries = {e.name: e for e in extract_python_regexes(trace_recorder_path) if e.name}
    js_entries = {e.name: e for e in extract_js_regexes(panel_bus_view_path) if e.name}

    mapped_js_names = {js_name for _, js_name, _ in SCRUB_REGEX_PARITY_MAP}
    for js_name in sorted(js_entries):
        if (
            js_name.startswith("EXPORT_")
            and js_name.endswith("_RE")
            and js_name not in mapped_js_names
        ):
            findings.append(
                ParityFinding(
                    py_name="<unmapped>",
                    js_name=js_name,
                    detail=(
                        f"{panel_bus_view_path.name} defines {js_name} which is not registered "
                        "in SCRUB_REGEX_PARITY_MAP"
                    ),
                )
            )

    for py_name, js_name, expect_js_global in SCRUB_REGEX_PARITY_MAP:
        py_entry = py_entries.get(py_name)
        js_entry = js_entries.get(js_name)
        if py_entry is None:
            findings.append(
                ParityFinding(
                    py_name=py_name,
                    js_name=js_name,
                    detail=f"missing Python regex constant {py_name} in {trace_recorder_path.name}",
                )
            )
            continue
        if js_entry is None:
            findings.append(
                ParityFinding(
                    py_name=py_name,
                    js_name=js_name,
                    detail=f"missing JavaScript regex constant {js_name} in {panel_bus_view_path.name}",
                )
            )
            continue

        js_pattern = _unescape_js_regex_slashes(js_entry.pattern)
        if py_entry.pattern != js_pattern:
            findings.append(
                ParityFinding(
                    py_name=py_name,
                    js_name=js_name,
                    detail=(
                        f"pattern drift between {py_name} and {js_name}:\n"
                        f"  Python: {py_entry.pattern!r}\n"
                        f"  JS    : {js_pattern!r}"
                    ),
                )
            )

        py_dotall = bool(py_entry.flags & re.DOTALL)
        js_dotall = "s" in js_entry.js_flags
        if py_dotall != js_dotall:
            findings.append(
                ParityFinding(
                    py_name=py_name,
                    js_name=js_name,
                    detail=(
                        f"DOTALL flag mismatch: Python re.DOTALL={py_dotall}, "
                        f"JS 's'={js_dotall} (js_flags={js_entry.js_flags!r})"
                    ),
                )
            )

        py_ignorecase = bool(py_entry.flags & re.IGNORECASE)
        js_ignorecase = "i" in js_entry.js_flags
        if py_ignorecase != js_ignorecase:
            findings.append(
                ParityFinding(
                    py_name=py_name,
                    js_name=js_name,
                    detail=(
                        f"IGNORECASE flag mismatch: Python re.IGNORECASE={py_ignorecase}, "
                        f"JS 'i'={js_ignorecase}"
                    ),
                )
            )

        py_multiline = bool(py_entry.flags & re.MULTILINE)
        js_multiline = "m" in js_entry.js_flags
        if py_multiline != js_multiline:
            findings.append(
                ParityFinding(
                    py_name=py_name,
                    js_name=js_name,
                    detail=(
                        f"MULTILINE flag mismatch: Python re.MULTILINE={py_multiline}, "
                        f"JS 'm'={js_multiline}"
                    ),
                )
            )

        js_global = "g" in js_entry.js_flags
        if js_global != expect_js_global:
            findings.append(
                ParityFinding(
                    py_name=py_name,
                    js_name=js_name,
                    detail=(
                        f"JS global flag mismatch on {js_name}: expected g={expect_js_global}, "
                        f"got js_flags={js_entry.js_flags!r}"
                    ),
                )
            )

        unexpected_js_flags = set(js_entry.js_flags) - {"g", "i", "m", "s"}
        if unexpected_js_flags:
            findings.append(
                ParityFinding(
                    py_name=py_name,
                    js_name=js_name,
                    detail=f"unexpected JS flags {sorted(unexpected_js_flags)!r} on {js_name}",
                )
            )

    return findings


def scan_repository(
    repo_root: Path = REPO_ROOT,
    *,
    time_limit_ms: float = DEFAULT_DYNAMIC_TIMEOUT_MS,
) -> tuple[list[RegexEntry], list[SafetyFinding], list[ParityFinding]]:
    """Scan all Python and JS regexes under ``custom_components/myhome/`` and check parity."""
    integration_dir = repo_root / "custom_components" / "myhome"
    frontend_dir = integration_dir / "frontend"

    entries: list[RegexEntry] = []
    for py_path in sorted(integration_dir.rglob("*.py")):
        entries.extend(extract_python_regexes(py_path))
    if frontend_dir.is_dir():
        for js_path in sorted(frontend_dir.rglob("*.js")):
            entries.extend(extract_js_regexes(js_path))

    safety_findings: list[SafetyFinding] = []
    for entry in entries:
        try:
            rel_file = entry.file.relative_to(repo_root).as_posix()
        except ValueError:
            rel_file = entry.file.as_posix()

        for rule, detail in analyze_regex_static(
            entry.pattern, entry.flags, language=entry.language
        ):
            safety_findings.append(
                SafetyFinding(
                    file=rel_file,
                    line=entry.line,
                    language=entry.language,
                    name=entry.name,
                    pattern=entry.pattern,
                    rule=rule,
                    detail=detail,
                )
            )

        for rule, detail in probe_regex_dynamic(
            entry.pattern,
            entry.flags,
            language=entry.language,
            time_limit_ms=time_limit_ms,
        ):
            safety_findings.append(
                SafetyFinding(
                    file=rel_file,
                    line=entry.line,
                    language=entry.language,
                    name=entry.name,
                    pattern=entry.pattern,
                    rule=rule,
                    detail=detail,
                )
            )

    parity_findings = check_scrub_regex_parity(
        repo_root / TRACE_RECORDER_REL,
        repo_root / PANEL_BUS_VIEW_REL,
    )
    return entries, safety_findings, parity_findings


def _format_report(
    entries: Iterable[RegexEntry],
    safety_findings: Sequence[SafetyFinding],
    parity_findings: Sequence[ParityFinding],
    elapsed_ms: float,
) -> str:
    entry_list = list(entries)
    py_count = sum(1 for e in entry_list if e.language == "python")
    js_count = sum(1 for e in entry_list if e.language == "javascript")
    lines = [
        f"Scanned {len(entry_list)} regex literals ({py_count} Python, {js_count} JavaScript) "
        f"and {len(SCRUB_REGEX_PARITY_MAP)} Python<->JS scrub regex mirror pairs in {elapsed_ms:.1f} ms."
    ]
    if parity_findings:
        lines.append(f"\nPython <-> JS parity failures ({len(parity_findings)}):")
        for pf in parity_findings:
            lines.append(f"  - [{pf.py_name} <-> {pf.js_name}] {pf.detail}")
    if safety_findings:
        lines.append(f"\nReDoS safety failures ({len(safety_findings)}):")
        for sf in safety_findings:
            label = f" ({sf.name})" if sf.name else ""
            lines.append(
                f"  - {sf.file}:{sf.line}{label} [{sf.rule}]: {sf.detail}\n    pattern: {sf.pattern!r}"
            )
    if not parity_findings and not safety_findings:
        lines.append("PASS: 0 ReDoS findings and 100% Python <-> JS scrub regex parity.")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify ReDoS safety and Python <-> JS scrub regex parity."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--time-limit-ms",
        type=float,
        default=DEFAULT_DYNAMIC_TIMEOUT_MS,
        help="Per-probe dynamic ReDoS timeout threshold in milliseconds.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    args = parser.parse_args(argv)

    t0 = time.perf_counter()
    entries, safety_findings, parity_findings = scan_repository(
        args.root, time_limit_ms=args.time_limit_ms
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    if args.json:
        payload = {
            "scanned_total": len(entries),
            "scanned_python": sum(1 for e in entries if e.language == "python"),
            "scanned_javascript": sum(1 for e in entries if e.language == "javascript"),
            "parity_pairs": len(SCRUB_REGEX_PARITY_MAP),
            "elapsed_ms": round(elapsed_ms, 2),
            "parity_findings": [pf.__dict__ for pf in parity_findings],
            "safety_findings": [sf.__dict__ for sf in safety_findings],
        }
        print(json.dumps(payload, indent=2))
    else:
        print(_format_report(entries, safety_findings, parity_findings, elapsed_ms))

    return 1 if (safety_findings or parity_findings) else 0


if __name__ == "__main__":
    sys.exit(main())
