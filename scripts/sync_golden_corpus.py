#!/usr/bin/env python3
"""Cross-Repository Golden Corpus Lockstep & Staged-Superset Synchronizer.

Implements Method 2 (Sub-Option 2B):
- `OpenWebNet-HA/OWNd` (`tests/golden/`) is the Canonical Golden Corpus.
- `OpenWebNet-HA/MyHOME` (`tests/golden/`) is a validated strict-superset
  staging buffer (`MyHOME >= OWNd`).

Modes:
- `--check`:
  1. Runs `validate_corpus(check_only=True)` in `MyHOME`.
  2. When `--ownd-dir` (default `../OWNd`) is present, also runs `OWNd`'s
     corpus validation, verifies byte-for-byte LF-normalized equality of
     `validate_corpus.py`, `test_golden_conformance.py`, and
     `test_golden_privacy.py`, verifies that `schema.json` is either
     byte-for-byte equal or a strictly backwards-compatible additive superset
     of `OWNd`'s `schema.json` (matching the `MyHOME >= OWNd` staged-superset
     contract when `OWNd@master` adds schema fields ahead of the pinned PyPI
     release), and enforces the Staged-Superset Contract:
       - 0 `OWNd` fixture IDs missing from `MyHOME`
       - 0 shared fixture IDs with divergent fields
       - 0 raw-frame ID collisions between `OWNd` and `MyHOME`
- `--from-ownd`:
  Syncs canonical `OWNd` infrastructure and frame records into `MyHOME` while
  preserving any staged `MyHOME`-only capture records, then rebuilds `corpus.json`.
- `--to-ownd`:
  Promotes all `MyHOME` Golden Corpus files and infrastructure upstream to
  `OWNd` (strictly normalized to `\\n` LF line endings) and rebuilds `OWNd`'s
  `corpus.json`.
"""

from __future__ import annotations

import argparse
import importlib.util
import inspect
import json
import sys
from pathlib import Path
from typing import Any

import yaml

MYHOME_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OWND_ROOT = MYHOME_ROOT.parent / "OWNd"

SCHEMA_RELPATH = "tests/golden/schema.json"

LOCKSTEP_INFRA_RELPATHS: tuple[str, ...] = (
    SCHEMA_RELPATH,
    "tools/golden/validate_corpus.py",
    "tests/test_golden_conformance.py",
    "tests/test_golden_privacy.py",
)

_EXACT_TOP_LEVEL_SCHEMA_KEYS: tuple[str, ...] = (
    "$schema",
    "title",
    "description",
    "type",
    "additionalProperties",
    "if",
    "then",
)

_KNOWN_TOP_LEVEL_SCHEMA_KEYS: frozenset[str] = frozenset(
    {*_EXACT_TOP_LEVEL_SCHEMA_KEYS, "required", "properties", "allOf"}
)

_SUPPORTED_PROP_SCHEMA_KEYS: frozenset[str] = frozenset(
    {
        "type",
        "enum",
        "pattern",
        "description",
        "items",
        "required",
        "properties",
        "additionalProperties",
    }
)


def _normalize_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _write_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_normalize_lf(text), encoding="utf-8", newline="\n")


def _run_validate_corpus(repo_root: Path, *, check_only: bool) -> int:
    validator_path = repo_root / "tools" / "golden" / "validate_corpus.py"
    if not validator_path.is_file():
        return 1
    spec = importlib.util.spec_from_file_location(
        f"validate_corpus_{repo_root.name}", validator_path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {validator_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sig = inspect.signature(module.validate_corpus)
    if check_only and "check_only" not in sig.parameters:
        return 1
    if "check_only" in sig.parameters:
        return int(module.validate_corpus(check_only=check_only))
    return int(module.validate_corpus())


def _record_payload_without_meta(rec: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in rec.items() if k != "_file"}


def _frame_key(rec: dict[str, Any]) -> tuple[str, str]:
    return (str(rec["frame"]), str(rec.get("context") or "scs"))


def _json_val_in(val: Any, seq: list[Any]) -> bool:
    """Return True when `val` matches an element in `seq` under JSON equality (`bool` != `int`)."""
    for item in seq:
        if isinstance(val, bool) or isinstance(item, bool):
            if type(val) is type(item) and val == item:
                return True
        elif val == item:
            return True
    return False


def _schema_type_set(schema_obj: dict[str, Any]) -> set[str] | None:
    """Return normalized JSON Schema `type` set, or None if absent/invalid."""
    raw_type = schema_obj.get("type")
    if isinstance(raw_type, str):
        return {raw_type}
    if isinstance(raw_type, list) and all(isinstance(item, str) for item in raw_type):
        return set(raw_type)
    return None


def _expand_schema_types(types: set[str]) -> set[str]:
    """Expand Draft-07 numeric type inclusion (`integer` is a subset of `number`)."""
    if "number" in types:
        return types | {"integer"}
    return set(types)


def _is_property_superset(
    prop_name: str,
    mh_prop: Any,
    ow_prop: Any,
) -> tuple[bool, bool, str | None]:
    """Verify `mh_prop` is a backwards-compatible superset of `ow_prop`.

    Returns `(is_compatible, is_strictly_widened, reason)`.
    """
    if not isinstance(mh_prop, dict) or not isinstance(ow_prop, dict):
        return False, False, f"property '{prop_name}' is not a schema mapping"
    if mh_prop == ow_prop:
        return True, False, None

    for key in (set(mh_prop) | set(ow_prop)) - _SUPPORTED_PROP_SCHEMA_KEYS:
        if mh_prop.get(key) != ow_prop.get(key) or (key in mh_prop) != (key in ow_prop):
            return False, False, f"property '{prop_name}' modified unsupported keyword '{key}'"

    widened = False

    if "type" in ow_prop or "type" in mh_prop:
        ow_types = _schema_type_set(ow_prop)
        mh_types = _schema_type_set(mh_prop)
        if ow_types is None or mh_types is None:
            return False, False, f"property '{prop_name}' has invalid type declaration"
        ow_effective = _expand_schema_types(ow_types)
        mh_effective = _expand_schema_types(mh_types)
        if not (ow_effective <= mh_effective):
            return (
                False,
                False,
                f"property '{prop_name}' narrowed type from {sorted(ow_types)} to {sorted(mh_types)}",
            )
        if ow_effective < mh_effective:
            widened = True

    if "enum" in ow_prop:
        ow_enum = ow_prop["enum"]
        mh_enum = mh_prop.get("enum")
        if not isinstance(ow_enum, list) or not isinstance(mh_enum, list):
            return False, False, f"property '{prop_name}' removed or corrupted enum"
        dropped = [val for val in ow_enum if not _json_val_in(val, mh_enum)]
        if dropped:
            return False, False, f"property '{prop_name}' dropped enum value(s): {dropped}"
        if any(not _json_val_in(val, ow_enum) for val in mh_enum):
            widened = True
    elif "enum" in mh_prop:
        return False, False, f"property '{prop_name}' added restricting enum"

    for exact_key in ("pattern", "items", "additionalProperties"):
        if (exact_key in mh_prop) != (exact_key in ow_prop) or mh_prop.get(exact_key) != ow_prop.get(
            exact_key
        ):
            return False, False, f"property '{prop_name}' modified '{exact_key}'"

    if "required" in mh_prop or "required" in ow_prop:
        ow_req = ow_prop.get("required", [])
        mh_req = mh_prop.get("required", [])
        if not isinstance(ow_req, list) or not isinstance(mh_req, list):
            return False, False, f"property '{prop_name}' has invalid required list"
        if not (set(mh_req) <= set(ow_req)):
            return (
                False,
                False,
                f"property '{prop_name}' added required key(s): {sorted(set(mh_req) - set(ow_req))}",
            )
        if set(mh_req) < set(ow_req):
            widened = True

    if "properties" in mh_prop or "properties" in ow_prop:
        ow_nested = ow_prop.get("properties")
        mh_nested = mh_prop.get("properties")
        if not isinstance(ow_nested, dict) or not isinstance(mh_nested, dict):
            return False, False, f"property '{prop_name}' has invalid nested properties"
        missing_nested = sorted(set(ow_nested) - set(mh_nested))
        if missing_nested:
            return False, False, f"property '{prop_name}' dropped nested key(s): {missing_nested}"
        added_nested = sorted(set(mh_nested) - set(ow_nested))
        if added_nested:
            if ow_prop.get("additionalProperties") is not False:
                return (
                    False,
                    False,
                    f"property '{prop_name}' added nested key(s) {added_nested} "
                    "without 'additionalProperties: false'",
                )
            bad_added_nested = [
                name for name in added_nested if not isinstance(mh_nested[name], dict)
            ]
            if bad_added_nested:
                return (
                    False,
                    False,
                    f"property '{prop_name}' added non-mapping nested key(s): {bad_added_nested}",
                )
            widened = True
        for nested_name in sorted(ow_nested):
            compat, nested_widened, reason = _is_property_superset(
                f"{prop_name}.{nested_name}", mh_nested[nested_name], ow_nested[nested_name]
            )
            if not compat:
                return False, False, reason
            if nested_widened:
                widened = True

    if mh_prop.get("description") != ow_prop.get("description") and not widened:
        return False, False, f"property '{prop_name}' changed description without widening schema"

    return True, widened, None


def _is_prop_cond_disjoint_from_ownd(prop_cond: dict[str, Any], ow_prop: dict[str, Any]) -> bool:
    """Return True when `prop_cond` can never match any value allowed by `ow_prop`."""
    if "type" in prop_cond:
        cond_types = _schema_type_set(prop_cond)
        ow_types = _schema_type_set(ow_prop)
        if (
            cond_types is not None
            and ow_types is not None
            and _expand_schema_types(cond_types).isdisjoint(_expand_schema_types(ow_types))
        ):
            return True

    if "const" in prop_cond:
        const_val = prop_cond["const"]
        ow_enum = ow_prop.get("enum")
        if isinstance(ow_enum, list) and not _json_val_in(const_val, ow_enum):
            return True
        if const_val is None:
            ow_types = _schema_type_set(ow_prop)
            if ow_types is not None and "null" not in ow_types:
                return True

    if "enum" in prop_cond and isinstance(prop_cond["enum"], list):
        ow_enum = ow_prop.get("enum")
        if isinstance(ow_enum, list) and all(
            not _json_val_in(v, ow_enum) for v in prop_cond["enum"]
        ):
            return True

    return False


def _is_vacuous_allof_clause(clause: Any, ow_schema: dict[str, Any]) -> bool:
    """Return True only when no record valid under `ow_schema` can trigger `clause['if']`."""
    if not isinstance(clause, dict) or set(clause) != {"if", "then"}:
        return False
    cond = clause["if"]
    if not isinstance(cond, dict) or not isinstance(clause["then"], dict):
        return False
    if not (set(cond) <= {"properties", "required"}):
        return False
    cond_props = cond.get("properties")
    if not isinstance(cond_props, dict) or not cond_props:
        return False

    ow_props = ow_schema.get("properties", {})
    ow_required = set(ow_schema.get("required", []))
    cond_required = set(cond.get("required", []))

    for prop_name, prop_cond in cond_props.items():
        if not isinstance(prop_cond, dict):
            continue
        if prop_name not in ow_props:
            if ow_schema.get("additionalProperties") is False and prop_name in cond_required:
                return True
            continue
        if prop_name in ow_required or prop_name in cond_required:
            if isinstance(ow_props[prop_name], dict) and _is_prop_cond_disjoint_from_ownd(
                prop_cond, ow_props[prop_name]
            ):
                return True

    return False


def _check_schema_superset(
    mh_schema: Any,
    ow_schema: Any,
    ownd_corpus: list[dict[str, Any]],
) -> list[str]:
    """Verify `mh_schema` is a strictly backwards-compatible additive superset of `ow_schema`.

    Returns a list of incompatibility reasons (empty list means valid additive superset).
    """
    if not isinstance(mh_schema, dict) or not isinstance(ow_schema, dict):
        return ["schema.json root must be a JSON object"]

    try:
        import jsonschema
    except ImportError:
        return ["jsonschema is required to verify non-identical schema.json superset"]

    for label, candidate in (("MyHOME", mh_schema), ("OWNd", ow_schema)):
        try:
            jsonschema.Draft7Validator.check_schema(candidate)
        except jsonschema.SchemaError as exc:
            return [f"{label} schema.json is not a valid Draft-07 schema: {exc.message}"]

    reasons: list[str] = []

    dropped_top = sorted(set(ow_schema) - set(mh_schema))
    if dropped_top:
        reasons.append(f"dropped top-level schema key(s): {dropped_top}")

    extra_top = sorted(set(mh_schema) - set(ow_schema) - {"allOf"})
    if extra_top:
        reasons.append(f"added unsupported top-level schema key(s): {extra_top}")

    for key in _EXACT_TOP_LEVEL_SCHEMA_KEYS:
        if mh_schema.get(key) != ow_schema.get(key):
            reasons.append(f"top-level schema keyword '{key}' differs")

    for key in (set(mh_schema) & set(ow_schema)) - _KNOWN_TOP_LEVEL_SCHEMA_KEYS:
        if mh_schema.get(key) != ow_schema.get(key):
            reasons.append(f"top-level schema keyword '{key}' differs")

    ow_req = ow_schema.get("required", [])
    mh_req = mh_schema.get("required", [])
    any_widened = False
    if not isinstance(ow_req, list) or not isinstance(mh_req, list):
        reasons.append("top-level 'required' must be a list")
    else:
        added_req = sorted(set(mh_req) - set(ow_req))
        if added_req:
            reasons.append(f"added required field(s): {added_req}")
        elif set(mh_req) < set(ow_req):
            any_widened = True

    ow_props = ow_schema.get("properties")
    mh_props = mh_schema.get("properties")
    if not isinstance(ow_props, dict) or not isinstance(mh_props, dict):
        reasons.append("top-level 'properties' must be a mapping")
    else:
        missing_props = sorted(set(ow_props) - set(mh_props))
        if missing_props:
            reasons.append(f"dropped schema property(ies): {missing_props}")
        added_props = sorted(set(mh_props) - set(ow_props))
        if added_props:
            if ow_schema.get("additionalProperties") is not False:
                reasons.append(
                    f"added schema property(ies) {added_props} "
                    "without 'additionalProperties: false'"
                )
            else:
                bad_added_props = [
                    name for name in added_props if not isinstance(mh_props[name], dict)
                ]
                if bad_added_props:
                    reasons.append(f"added non-mapping schema property(ies): {bad_added_props}")
                else:
                    any_widened = True
        for prop_name in sorted(set(ow_props) & set(mh_props)):
            compat, widened, prop_reason = _is_property_superset(
                prop_name, mh_props[prop_name], ow_props[prop_name]
            )
            if not compat and prop_reason is not None:
                reasons.append(prop_reason)
            elif widened:
                any_widened = True

    ow_all_of = ow_schema.get("allOf", [])
    mh_all_of = mh_schema.get("allOf", [])
    if not isinstance(ow_all_of, list) or not isinstance(mh_all_of, list):
        reasons.append("top-level 'allOf' must be a list")
    else:
        for ow_clause in ow_all_of:
            if ow_clause not in mh_all_of:
                reasons.append("dropped existing OWNd 'allOf' constraint")
        for mh_clause in mh_all_of:
            if mh_clause not in ow_all_of and not _is_vacuous_allof_clause(mh_clause, ow_schema):
                reasons.append("added non-vacuous 'allOf' constraint that may reject OWNd records")

    if not reasons and not any_widened:
        reasons.append("schema.json text differs without additive schema widening")

    if not reasons:
        validator = jsonschema.Draft7Validator(mh_schema)
        for rec in ownd_corpus:
            payload = _record_payload_without_meta(rec)
            errs = list(validator.iter_errors(payload))
            if errs:
                reasons.append(
                    f"OWNd record '{rec.get('id', '?')}' fails MyHOME schema.json: {errs[0].message}"
                )
                if len(reasons) >= 5:
                    break

    return reasons


def check_staged_superset(
    myhome_root: Path = MYHOME_ROOT,
    ownd_root: Path | None = DEFAULT_OWND_ROOT,
    *,
    require_ownd: bool = False,
) -> tuple[bool, list[str]]:
    """Verify local corpus validity and (when `ownd_root` exists) cross-repo lockstep."""
    messages: list[str] = []

    rc_local = _run_validate_corpus(myhome_root, check_only=True)
    if rc_local != 0:
        messages.append("MyHOME validate_corpus(check_only=True) failed.")
        return False, messages
    messages.append("MyHOME local Golden Corpus schema & corpus.json sync: OK")

    if ownd_root is None or not (ownd_root / "tests" / "golden" / "corpus.json").is_file():
        if require_ownd:
            messages.append(
                f"Required OWNd checkout not found at {ownd_root}; cannot verify cross-repo lockstep."
            )
            return False, messages
        messages.append(
            f"Sibling OWNd checkout not present at {ownd_root}; skipped cross-repo diff."
        )
        return True, messages

    ok = True
    schema_needs_superset_check = False
    for rel in LOCKSTEP_INFRA_RELPATHS:
        mh_file = myhome_root / rel
        ow_file = ownd_root / rel
        if not mh_file.is_file() or not ow_file.is_file():
            messages.append(f"Missing lockstep file: {rel}")
            ok = False
            continue
        if _normalize_lf(mh_file.read_text(encoding="utf-8")) != _normalize_lf(
            ow_file.read_text(encoding="utf-8")
        ):
            if rel == SCHEMA_RELPATH:
                schema_needs_superset_check = True
            else:
                messages.append(f"Infrastructure drift between MyHOME and OWNd: {rel}")
                ok = False

    rc_ownd = _run_validate_corpus(ownd_root, check_only=True)
    if rc_ownd != 0:
        messages.append(f"OWNd validate_corpus(check_only=True) failed at {ownd_root}.")
        return False, messages

    myhome_corpus: list[dict[str, Any]] = json.loads(
        (myhome_root / "tests" / "golden" / "corpus.json").read_text(encoding="utf-8")
    )
    ownd_corpus: list[dict[str, Any]] = json.loads(
        (ownd_root / "tests" / "golden" / "corpus.json").read_text(encoding="utf-8")
    )

    if schema_needs_superset_check:
        try:
            mh_schema = json.loads((myhome_root / SCHEMA_RELPATH).read_text(encoding="utf-8"))
            ow_schema = json.loads((ownd_root / SCHEMA_RELPATH).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            messages.append(
                f"Infrastructure drift between MyHOME and OWNd: {SCHEMA_RELPATH} "
                f"(unreadable JSON: {exc})"
            )
            ok = False
        else:
            schema_errors = _check_schema_superset(mh_schema, ow_schema, ownd_corpus)
            if schema_errors:
                messages.append(
                    f"Infrastructure drift between MyHOME and OWNd: {SCHEMA_RELPATH} "
                    f"({'; '.join(schema_errors)})"
                )
                ok = False
            else:
                messages.append(
                    "Schema Staged-Superset OK: MyHOME tests/golden/schema.json is a "
                    "backwards-compatible additive superset of OWNd."
                )

    myhome_by_id = {r["id"]: r for r in myhome_corpus}
    ownd_by_id = {r["id"]: r for r in ownd_corpus}
    myhome_by_frame = {_frame_key(r): r["id"] for r in myhome_corpus}
    ownd_by_frame = {_frame_key(r): r["id"] for r in ownd_corpus}

    missing_in_myhome = sorted(set(ownd_by_id) - set(myhome_by_id))
    if missing_in_myhome:
        messages.append(
            f"MyHOME is missing {len(missing_in_myhome)} canonical OWNd fixture ID(s): "
            f"{missing_in_myhome[:10]}"
        )
        ok = False

    divergent_shared: list[str] = []
    for fid in sorted(set(ownd_by_id) & set(myhome_by_id)):
        if _record_payload_without_meta(ownd_by_id[fid]) != _record_payload_without_meta(
            myhome_by_id[fid]
        ):
            divergent_shared.append(fid)
    if divergent_shared:
        messages.append(
            f"{len(divergent_shared)} shared fixture ID(s) diverge between OWNd and MyHOME: "
            f"{divergent_shared[:10]}"
        )
        ok = False

    frame_collisions: list[str] = []
    for raw_frame, frame_ctx in sorted(set(ownd_by_frame) & set(myhome_by_frame)):
        key = (raw_frame, frame_ctx)
        if ownd_by_frame[key] != myhome_by_frame[key]:
            frame_collisions.append(
                f"{raw_frame} (context={frame_ctx!r}): "
                f"OWNd={ownd_by_frame[key]} vs MyHOME={myhome_by_frame[key]}"
            )
    if frame_collisions:
        messages.append(
            f"{len(frame_collisions)} raw-frame ID collision(s): {frame_collisions[:10]}"
        )
        ok = False

    staged_only = sorted(set(myhome_by_id) - set(ownd_by_id))
    if ok:
        messages.append(
            f"Staged-Superset Contract OK: MyHOME={len(myhome_by_id)} >= OWNd={len(ownd_by_id)} "
            f"({len(staged_only)} staged MyHOME-only fixture(s))."
        )
    return ok, messages


def sync_from_ownd(myhome_root: Path = MYHOME_ROOT, ownd_root: Path = DEFAULT_OWND_ROOT) -> int:
    """Pull canonical `OWNd` infrastructure and frame records into `MyHOME`, preserving staged extras."""
    if not (ownd_root / "tests" / "golden" / "frames").is_dir():
        print(f"[ERROR] OWNd golden directory not found at {ownd_root}")
        return 1

    ownd_frames_dir = ownd_root / "tests" / "golden" / "frames"
    myhome_frames_dir = myhome_root / "tests" / "golden" / "frames"

    ownd_frame_to_id: dict[tuple[str, str], str] = {}
    ownd_all_ids: set[str] = set()
    ownd_yaml_records: dict[str, list[dict[str, Any]]] = {}
    for yf in sorted(ownd_frames_dir.glob("*.yaml")):
        recs = yaml.safe_load(yf.read_text(encoding="utf-8")) or []
        ownd_yaml_records[yf.name] = recs
        for r in recs:
            ownd_all_ids.add(r["id"])
            ownd_frame_to_id[_frame_key(r)] = r["id"]

    planned_writes: dict[Path, str] = {}
    planned_unlinks: list[Path] = []
    total_staged_extras = 0

    for fname, ownd_recs in ownd_yaml_records.items():
        mh_file = myhome_frames_dir / fname
        staged_extras: list[dict[str, Any]] = []
        if mh_file.is_file():
            mh_recs = yaml.safe_load(mh_file.read_text(encoding="utf-8")) or []
            for r in mh_recs:
                if r["id"] not in ownd_all_ids:
                    fkey = _frame_key(r)
                    if fkey in ownd_frame_to_id:
                        print(
                            f"[ERROR] Raw-frame ID collision during --from-ownd on {r['frame']} "
                            f"(context={fkey[1]!r}): "
                            f"OWNd={ownd_frame_to_id[fkey]} vs MyHOME={r['id']}"
                        )
                        return 1
                    staged_extras.append(r)
        total_staged_extras += len(staged_extras)
        if not staged_extras:
            planned_writes[mh_file] = (ownd_frames_dir / fname).read_text(encoding="utf-8")
        else:
            # Keep OWNd's file text (comments, quoting) and append only the staged records.
            staged_yaml = yaml.safe_dump(staged_extras, sort_keys=False, allow_unicode=True)
            if ownd_recs:
                ownd_text = _normalize_lf(
                    (ownd_frames_dir / fname).read_text(encoding="utf-8")
                )
                planned_writes[mh_file] = ownd_text.rstrip("\n") + "\n\n" + staged_yaml
            else:
                planned_writes[mh_file] = staged_yaml

    if myhome_frames_dir.is_dir():
        for mh_only_file in sorted(myhome_frames_dir.glob("*.yaml")):
            if mh_only_file.name in ownd_yaml_records:
                continue
            mh_recs = yaml.safe_load(mh_only_file.read_text(encoding="utf-8")) or []
            remaining_extras: list[dict[str, Any]] = []
            for r in mh_recs:
                if r["id"] in ownd_all_ids:
                    continue
                fkey = _frame_key(r)
                if fkey in ownd_frame_to_id:
                    print(
                        f"[ERROR] Raw-frame ID collision during --from-ownd on {r['frame']} "
                        f"(context={fkey[1]!r}): "
                        f"OWNd={ownd_frame_to_id[fkey]} vs MyHOME={r['id']}"
                    )
                    return 1
                remaining_extras.append(r)
            total_staged_extras += len(remaining_extras)
            if not remaining_extras:
                planned_unlinks.append(mh_only_file)
            elif len(remaining_extras) != len(mh_recs):
                planned_writes[mh_only_file] = yaml.safe_dump(
                    remaining_extras, sort_keys=False, allow_unicode=True
                )

    myhome_frames_dir.mkdir(parents=True, exist_ok=True)
    for rel in LOCKSTEP_INFRA_RELPATHS:
        src = ownd_root / rel
        if src.is_file():
            _write_lf(myhome_root / rel, src.read_text(encoding="utf-8"))

    for dst_path, content in planned_writes.items():
        _write_lf(dst_path, content)
    for stale_path in planned_unlinks:
        stale_path.unlink()

    if total_staged_extras == 0:
        for doc_rel in (
            "tests/golden/SOURCE.yaml",
            "tests/golden/README.md",
            "docs/protocol_conformance_matrix.md",
        ):
            src_doc = ownd_root / doc_rel
            if src_doc.is_file():
                _write_lf(myhome_root / doc_rel, src_doc.read_text(encoding="utf-8"))
    elif not (myhome_root / "tests/golden/SOURCE.yaml").is_file():
        src_source = ownd_root / "tests/golden/SOURCE.yaml"
        if src_source.is_file():
            _write_lf(
                myhome_root / "tests/golden/SOURCE.yaml",
                src_source.read_text(encoding="utf-8"),
            )

    return _run_validate_corpus(myhome_root, check_only=False)


def sync_to_ownd(myhome_root: Path = MYHOME_ROOT, ownd_root: Path = DEFAULT_OWND_ROOT) -> int:
    """Promote all `MyHOME` Golden Corpus fixtures & infrastructure upstream to `OWNd` (LF-normalized)."""
    if not (ownd_root / "tests" / "golden").is_dir():
        print(f"[ERROR] OWNd golden directory not found at {ownd_root}")
        return 1

    for rel in (
        *LOCKSTEP_INFRA_RELPATHS,
        "tests/golden/SOURCE.yaml",
        "tests/golden/README.md",
        "docs/protocol_conformance_matrix.md",
    ):
        src = myhome_root / rel
        if src.is_file():
            _write_lf(ownd_root / rel, src.read_text(encoding="utf-8"))

    mh_frames_dir = myhome_root / "tests" / "golden" / "frames"
    ow_frames_dir = ownd_root / "tests" / "golden" / "frames"
    mh_yaml_names = {yf.name for yf in mh_frames_dir.glob("*.yaml")}
    for stale_ow_file in sorted(ow_frames_dir.glob("*.yaml")):
        if stale_ow_file.name not in mh_yaml_names:
            stale_ow_file.unlink()
    for yf in sorted(mh_frames_dir.glob("*.yaml")):
        _write_lf(ow_frames_dir / yf.name, yf.read_text(encoding="utf-8"))

    return _run_validate_corpus(ownd_root, check_only=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Synchronize and verify the OpenWebNet Golden Corpus between OWNd and MyHOME."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--check",
        action="store_true",
        help="Verify local validity and Staged-Superset lockstep against OWNd.",
    )
    group.add_argument(
        "--from-ownd",
        action="store_true",
        help="Pull canonical OWNd Golden Corpus updates into MyHOME while preserving staged extras.",
    )
    group.add_argument(
        "--to-ownd",
        action="store_true",
        help="Promote staged MyHOME Golden Corpus fixtures upstream into OWNd (LF-normalized).",
    )
    parser.add_argument(
        "--ownd-dir",
        type=Path,
        default=DEFAULT_OWND_ROOT,
        help="Path to sibling OWNd checkout (default: ../OWNd).",
    )
    parser.add_argument(
        "--require-ownd",
        action="store_true",
        help="Fail `--check` if `--ownd-dir` does not point to a valid OWNd checkout.",
    )
    args = parser.parse_args(argv)

    if args.check:
        ok, messages = check_staged_superset(
            MYHOME_ROOT, args.ownd_dir, require_ownd=args.require_ownd
        )
        for m in messages:
            print(m)
        return 0 if ok else 1
    if args.from_ownd:
        return sync_from_ownd(MYHOME_ROOT, args.ownd_dir)
    return sync_to_ownd(MYHOME_ROOT, args.ownd_dir)


if __name__ == "__main__":
    sys.exit(main())
