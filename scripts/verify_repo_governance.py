#!/usr/bin/env python3
"""Verify compulsory non-author Owner audit & repository governance invariants.

Validates:
1. Local repository governance files in MyHOME (and sibling OWNd when `--ownd-dir`
   is supplied):
   - `.github/CODEOWNERS` assigns every rule exclusively to `@OpenWebNet-HA/owners`
     (including `*` and `/.github/`), with zero ownerless unowning rules or extra
     OR-owners.
   - `custom_components/myhome/manifest.json` lists `@anotherjulien`, `@gdluck`,
     and `@GreenGrassBlueOcean` under `codeowners`.
   - `.github/workflows/docs.yml` enforces uncommented `origin/master` ancestry
     and `manifest.json` version parity before mutating `gh-pages` via `mike`.
   - Required status-check workflows trigger on `pull_request` across all protected
     branches (`main`, `master`, `v2-*`, `release/*`, `chore/release-*`) without
     negated patterns, path filters, or branch-ignore exclusions that deadlock PRs.
   - `OWNd/.github/workflows/release.yml` (when `--ownd-dir` is supplied) enforces
     uncommented `origin/master` ancestry and `OWNd` version parity in its release
     jobs before building or publishing to PyPI.
2. Live GitHub REST API ruleset and environment payload validators (callable from
   unit tests or via `--live-json PATH` snapshots) asserting `target == 'branch'`,
   empty `ref_name.exclude`, zero `bypass_actors`, compulsory non-author
   `@OpenWebNet-HA/owners` Team approval on `*`, `require_last_push_approval`,
   `dismiss_stale_reviews_on_push`, `required_review_thread_resolution`,
   `gh-pages-integrity` branch protection, immutable release tags (`~ALL`), and
   `prevent_self_review` by the `owners` Team on `OWNd`'s `pypi` environment.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
REQUIRED_CODEOWNER_TEAM = "@OpenWebNet-HA/owners"
REQUIRED_OWNER_TEAM_SLUG = "owners"
REQUIRED_MANIFEST_CODEOWNERS = (
    "@anotherjulien",
    "@gdluck",
    "@GreenGrassBlueOcean",
)
REQUIRED_PROTECTED_REFS = (
    "~DEFAULT_BRANCH",
    "refs/heads/main",
    "refs/heads/v2-*",
    "refs/heads/release/*",
    "refs/heads/chore/release-*",
)
REQUIRED_WORKFLOW_BRANCH_PATTERNS = (
    "main",
    "master",
    "v2-*",
    "release/*",
    "chore/release-*",
)
REQUIRED_CHECK_WORKFLOWS = (
    "validate.yml",
    "hassfest.yml",
    "pypi_standards.yml",
    "test-coverage.yaml",
    "strict-typing.yml",
    "quality-scale.yml",
    "ownd-smoke.yml",
)
BRANCH_FILTERED_REQUIRED_WORKFLOWS = (
    "pypi_standards.yml",
    "quality-scale.yml",
    "ownd-smoke.yml",
)
REQUIRED_MYHOME_STATUS_CHECKS = (
    "validate",
    "Validate PyPI Packaging Standards",
    "Run Pytest Suite & Coverage (Python 3.14)",
    "test-coverage",
    "mypy-ratchet",
    "Audit quality_scale.yaml",
    "OWNd (pinned / Py3.14)",
)
REQUIRED_OWND_STATUS_CHECKS = (
    "Tests & Coverage (Python 3.11)",
    "Tests & Coverage (Python 3.12)",
    "Tests & Coverage (Python 3.13)",
    "Tests & Coverage (Python 3.14)",
    "Static analysis",
    "Build package",
    "Golden corpus & smoke gates",
    "MyHOME test suite",
)
_MIKE_MUTATION_COMMANDS = (
    "mike deploy",
    "mike delete",
    "mike set-default",
    "mike retitle",
)
_ANCESTRY_CMD = "git merge-base --is-ancestor HEAD refs/remotes/origin/master"
_FORBIDDEN_WORKFLOW_FILTERS = (
    "_flow_mapping",
    "_unclosed_flow",
    "branches-ignore",
    "paths",
    "paths-ignore",
)
_BUNDLE_SINGULAR_VALIDATORS: dict[str, Callable[[dict[str, Any]], list[str]]] = {}
_BUNDLE_PLURAL_VALIDATORS: dict[str, Callable[[dict[str, Any]], list[str]]] = {}
_BUNDLE_METADATA_KEYS = frozenset({"$schema", "repository", "repo", "captured_at", "description"})


def _split_codeowners_tokens(line: str) -> list[str]:
    """Split a stripped non-empty CODEOWNERS rule line on unescaped whitespace."""
    tokens: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in line:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            buf.append(ch)
            escaped = True
        elif ch.isspace():
            if buf:
                tokens.append("".join(buf))
                buf.clear()
        else:
            buf.append(ch)
    tokens.append("".join(buf))
    return tokens


def _iter_codeowners_entries(content: str) -> list[tuple[int, str, tuple[str, ...]]]:
    """Return `(lineno, pattern, owners)` for every non-comment line in CODEOWNERS.

    GitHub CODEOWNERS only recognizes `#` comments at the start of a line; inline `#`
    tokens on a rule line are treated by GitHub as invalid owner handles, so we
    deliberately preserve them to fail validation rather than masking syntax errors.
    """
    entries: list[tuple[int, str, tuple[str, ...]]] = []
    for lineno, raw_line in enumerate(content.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = _split_codeowners_tokens(stripped)
        entries.append((lineno, parts[0], tuple(parts[1:])))
    return entries


def parse_codeowners(content: str) -> dict[str, tuple[str, ...]]:
    """Parse non-comment CODEOWNERS rules into `{pattern: (owner, ...)}` (last match wins)."""
    rules: dict[str, tuple[str, ...]] = {}
    for _, pattern, owners in _iter_codeowners_entries(content):
        rules[pattern] = owners
    return rules


def validate_codeowners_file(codeowners_path: Path) -> list[str]:
    """Verify `.github/CODEOWNERS` enforces `@OpenWebNet-HA/owners` without dilution or unowning."""
    if not codeowners_path.is_file():
        return [f"Missing required CODEOWNERS file: {codeowners_path}"]

    content = codeowners_path.read_text(encoding="utf-8")
    entries = _iter_codeowners_entries(content)
    rules = parse_codeowners(content)
    errors: list[str] = []
    flagged_patterns: set[str] = set()

    for lineno, pattern, owners in entries:
        if pattern.startswith(("!", "[", "^[")):
            errors.append(
                f"{codeowners_path}:{lineno}: unsupported GitHub CODEOWNERS pattern {pattern!r}"
            )
            flagged_patterns.add(pattern)
        elif not owners:
            errors.append(
                f"{codeowners_path}:{lineno}: pattern {pattern!r} has no owners "
                "(ownerless unowning rules are forbidden)"
            )
            flagged_patterns.add(pattern)
        elif owners != (REQUIRED_CODEOWNER_TEAM,):
            errors.append(
                f"{codeowners_path}:{lineno}: pattern {pattern!r} must assign exclusively "
                f"{REQUIRED_CODEOWNER_TEAM} without extra OR-owners (got {list(owners)!r})"
            )
            flagged_patterns.add(pattern)

    for pattern in ("*", "/.github/"):
        owners = rules.get(pattern, ())
        if owners != (REQUIRED_CODEOWNER_TEAM,) and pattern not in flagged_patterns:
            errors.append(
                f"{codeowners_path}: pattern {pattern!r} must require {REQUIRED_CODEOWNER_TEAM} "
                f"(got {list(owners)!r})"
            )
    return errors


def _iter_unquoted_chars(line: str) -> list[tuple[int, str]]:
    """Return `(index, char)` for characters outside single and double quotes."""
    unquoted: list[tuple[int, str]] = []
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if not in_single and not in_double:
            unquoted.append((idx, ch))
    return unquoted


def _strip_yaml_shell_comment(raw_line: str) -> str:
    """Strip unquoted YAML/POSIX-shell `#` comments while preserving leading indentation."""
    for idx, ch in _iter_unquoted_chars(raw_line):
        if ch == "#" and (idx == 0 or raw_line[idx - 1].isspace()):
            return raw_line[:idx].rstrip()
    return raw_line.rstrip()


def _strip_yaml_run_prefix(line: str) -> str:
    """Strip an inline YAML `run:` or `- run:` prefix if present on a single-line step."""
    candidate = line[1:].lstrip() if line.startswith("-") else line
    if candidate.startswith("run:"):
        rest = candidate[4:].strip()
        if rest and rest[0] not in "|>":
            return rest
    return line


def _active_lines(text: str) -> list[str]:
    """Return stripped non-empty, non-comment lines from a workflow file."""
    lines: list[str] = []
    for raw_line in text.splitlines():
        cleaned = _strip_yaml_shell_comment(raw_line).strip()
        if cleaned:
            lines.append(cleaned)
    return lines


def _split_workflow_jobs(text: str) -> dict[str, list[str]]:
    """Split a workflow file with top-level `jobs:` into `{job_id: [active_lines]}`."""
    jobs: dict[str, list[str]] = {}
    in_jobs = False
    job_indent: int | None = None
    current_job: str | None = None

    for raw_line in text.splitlines():
        cleaned = _strip_yaml_shell_comment(raw_line)
        stripped = cleaned.lstrip()
        if not stripped:
            continue
        indent = len(cleaned) - len(stripped)

        if indent == 0:
            if in_jobs:
                break
            key_part, sep, _ = stripped.partition(":")
            if sep == ":" and key_part.strip().strip("\"'") == "jobs":
                in_jobs = True
            continue

        if not in_jobs:
            continue

        if job_indent is None:
            job_indent = indent

        if indent == job_indent and not stripped.startswith("-"):
            job_key, job_sep, _ = stripped.partition(":")
            if job_sep == ":":
                current_job = job_key.strip().strip("\"'")
                jobs[current_job] = []
        elif current_job is not None and indent > job_indent:
            jobs[current_job].append(stripped)

    return jobs


def _parse_inline_yaml_list(value: str) -> list[str]:
    """Parse an inline YAML sequence such as `[main, master, "release/*"]`."""
    inner = value[1:-1].strip()
    if not inner:
        return []
    return [part.strip().strip("\"'") for part in inner.split(",") if part.strip()]


def _extract_workflow_on_events(wf_text: str) -> dict[str, dict[str, list[str]]]:
    """Extract top-level `on:` trigger events and their list filters using stdlib only."""
    events: dict[str, dict[str, list[str]]] = {}
    in_on = False
    event_indent: int | None = None
    current_event: str | None = None
    current_filter: str | None = None
    filter_indent: int | None = None

    for raw_line in wf_text.splitlines():
        cleaned = _strip_yaml_shell_comment(raw_line)
        stripped = cleaned.lstrip()
        if not stripped:
            continue
        indent = len(cleaned) - len(stripped)

        if indent == 0:
            if in_on:
                break
            key_part, sep, rest = stripped.partition(":")
            if sep == ":" and key_part.strip().strip("\"'") == "on":
                inline = rest.strip()
                if inline.startswith("[") and inline.endswith("]"):
                    return {ev: {} for ev in _parse_inline_yaml_list(inline)}
                if inline:
                    return {inline.strip("\"'"): {}}
                in_on = True
            continue

        if not in_on:
            continue

        if event_indent is None:
            event_indent = indent

        if indent == event_indent and not stripped.startswith("-"):
            ev_key, ev_sep, ev_rest = stripped.partition(":")
            if ev_sep == ":":
                current_event = ev_key.strip().strip("\"'")
                ev_inline = ev_rest.strip()
                events[current_event] = (
                    {"_flow_mapping": [ev_inline]}
                    if ev_inline.startswith("{") and ev_inline != "{}"
                    else {}
                )
                current_filter = None
                filter_indent = None
        elif current_event is not None and indent > event_indent:
            if (filter_indent is None or indent <= filter_indent) and not stripped.startswith("-"):
                fk, fsep, frest = stripped.partition(":")
                if fsep == ":":
                    current_filter = fk.strip().strip("\"'")
                    filter_indent = indent
                    fval = frest.strip()
                    if fval.startswith("[") and fval.endswith("]"):
                        events[current_event][current_filter] = _parse_inline_yaml_list(fval)
                    elif fval.startswith(("[", "{")):
                        events[current_event]["_unclosed_flow"] = [fval]
                        current_filter = None
                    elif fval:
                        events[current_event][current_filter] = [fval.strip("\"'")]
                    else:
                        events[current_event][current_filter] = []
            elif (
                current_filter is not None
                and filter_indent is not None
                and indent >= filter_indent
                and stripped.startswith("-")
            ):
                item = stripped[1:].strip().strip("\"'")
                if item:
                    events[current_event][current_filter].append(item)

    return events


def _is_same_line_closed_if(cmd: str) -> bool:
    return cmd == "fi" or cmd.endswith(("; fi", ";fi"))


def _is_dead_if_condition(cmd: str) -> bool:
    cond = cmd[3:].partition(";")[0].strip()
    return cond in ("false", "! true", "[ 0 = 1 ]", "[ '0' = '1' ]", '[ "0" = "1" ]')


def _has_unquoted_shell_chain(cmd: str) -> bool:
    """Return True if `||`, `&&`, or `;` appears outside quotes (e.g. `python -c '...' || true`)."""
    for idx, ch in _iter_unquoted_chars(cmd):
        if ch == ";" or (ch in "|&" and idx + 1 < len(cmd) and cmd[idx + 1] == ch):
            return True
    return False


def _iter_guarded_commands(lines: list[str]) -> list[tuple[int, str, bool, bool]]:
    """Return `(idx, normalized_cmd, errexit_disabled, inside_dead_if)` for active lines."""
    result: list[tuple[int, str, bool, bool]] = []
    errexit_disabled = False
    dead_if_stack: list[bool] = []

    for idx, raw in enumerate(lines):
        cmd = _strip_yaml_run_prefix(raw)
        if cmd in ("set +e", "set +o errexit"):
            errexit_disabled = True
        elif cmd in ("set -e", "set -o errexit"):
            errexit_disabled = False

        inside_dead_if = any(dead_if_stack)
        result.append((idx, cmd, errexit_disabled, inside_dead_if))

        if cmd.startswith("if ") and not _is_same_line_closed_if(cmd):
            dead_if_stack.append(inside_dead_if or _is_dead_if_condition(cmd))
        elif cmd == "fi" and dead_if_stack:
            dead_if_stack.pop()

    return result


def _has_master_ancestry_guard(lines: list[str]) -> bool:
    """Verify `git merge-base --is-ancestor HEAD refs/remotes/origin/master` fails the run."""
    guarded = _iter_guarded_commands(lines)
    for idx, cmd, errexit_disabled, inside_dead_if in guarded:
        if inside_dead_if:
            continue
        if cmd == f"{_ANCESTRY_CMD} || exit 1":
            return True
        if cmd == _ANCESTRY_CMD and not errexit_disabled:
            return True
        if cmd.startswith(f"if ! {_ANCESTRY_CMD}") and "||" not in cmd:
            if _is_same_line_closed_if(cmd):
                clauses = [c.strip() for c in cmd.split(";")]
                if any(c == "exit 1" or c.endswith("then exit 1") for c in clauses):
                    return True
                continue
            depth = 1
            has_exit = False
            for _, inner_cmd, _, _ in guarded[idx + 1 :]:
                if inner_cmd.startswith("if ") and not _is_same_line_closed_if(inner_cmd):
                    depth += 1
                elif inner_cmd == "fi":
                    depth -= 1
                    if depth == 0:
                        if has_exit:
                            return True
                        break
                elif depth == 1 and inner_cmd == "exit 1":
                    has_exit = True
    return False


def _is_valid_version_guard_cmd(
    cmd: str,
    *,
    env_var: str,
    required_markers: tuple[str, ...],
) -> bool:
    """Verify a `python -c` command compares `env_var` against package version and exits on mismatch."""
    if not cmd.startswith(("python ", "python3 ")) or _has_unquoted_shell_chain(cmd):
        return False
    normalized = cmd.replace("'", '"')
    return (
        env_var in cmd
        and all(marker in normalized for marker in required_markers)
        and ("==" in cmd or "!=" in cmd)
        and "sys.exit(" in cmd
        and ("if " in cmd or "else " in cmd)
    )


def _has_myhome_version_guard(lines: list[str]) -> bool:
    for _, cmd, errexit_disabled, inside_dead_if in _iter_guarded_commands(lines):
        if errexit_disabled or inside_dead_if:
            continue
        if _is_valid_version_guard_cmd(
            cmd,
            env_var="RELEASE_TAG",
            required_markers=("custom_components/myhome/manifest.json", '"version"'),
        ):
            return True
    return False


def _has_ownd_version_guard(lines: list[str]) -> bool:
    for _, cmd, errexit_disabled, inside_dead_if in _iter_guarded_commands(lines):
        if errexit_disabled or inside_dead_if:
            continue
        if _is_valid_version_guard_cmd(
            cmd,
            env_var="TARGET_TAG",
            required_markers=("OWNd.__version__",),
        ) or _is_valid_version_guard_cmd(
            cmd,
            env_var="TARGET_TAG",
            required_markers=("OWNd/__init__.py", "__version__"),
        ):
            return True
    return False


def _validate_required_check_workflows(wf_dir: Path) -> list[str]:
    """Ensure all 7 required status-check workflows trigger on PRs to every protected branch."""
    errors: list[str] = []
    for wf_name in REQUIRED_CHECK_WORKFLOWS:
        wf_path = wf_dir / wf_name
        if not wf_path.is_file():
            errors.append(f"Missing required status-check workflow: {wf_path}")
            continue

        events = _extract_workflow_on_events(wf_path.read_text(encoding="utf-8"))
        if "pull_request" not in events:
            errors.append(f"{wf_path}: required check workflow must trigger on 'pull_request'")
            continue

        pr_cfg = events["pull_request"]
        for forbidden_filter in _FORBIDDEN_WORKFLOW_FILTERS:
            if forbidden_filter in pr_cfg:
                errors.append(
                    f"{wf_path}: pull_request.{forbidden_filter} is forbidden on required "
                    "status-check workflows (causes PR merge deadlock)"
                )
        if "types" in pr_cfg and not {"opened", "synchronize", "reopened"}.issubset(
            set(pr_cfg["types"])
        ):
            errors.append(
                f"{wf_path}: pull_request.types must include opened, synchronize, and reopened"
            )
        if "branches" in pr_cfg:
            pr_list = pr_cfg["branches"]
            negated_pr = [b for b in pr_list if b.startswith("!")]
            if negated_pr:
                errors.append(
                    f"{wf_path}: negated pull_request.branches patterns forbidden: {negated_pr!r}"
                )
            pr_branches = set(pr_list)
            missing_pr = [p for p in REQUIRED_WORKFLOW_BRANCH_PATTERNS if p not in pr_branches]
            if missing_pr:
                errors.append(
                    f"{wf_path}: pull_request.branches missing protected patterns {missing_pr!r}"
                )

        if "push" in events:
            push_cfg = events["push"]
            for forbidden_filter in _FORBIDDEN_WORKFLOW_FILTERS:
                if forbidden_filter in push_cfg:
                    errors.append(
                        f"{wf_path}: push.{forbidden_filter} is forbidden on required "
                        "status-check workflows"
                    )
            if "branches" in push_cfg:
                negated_push = [b for b in push_cfg["branches"] if b.startswith("!")]
                if negated_push:
                    errors.append(
                        f"{wf_path}: negated push.branches patterns forbidden: {negated_push!r}"
                    )

        if wf_name in BRANCH_FILTERED_REQUIRED_WORKFLOWS:
            if "push" not in events:
                errors.append(f"{wf_path}: required check workflow must trigger on 'push'")
            elif "branches" in events["push"]:
                push_branches = set(events["push"]["branches"])
                missing_push = [
                    p for p in REQUIRED_WORKFLOW_BRANCH_PATTERNS if p not in push_branches
                ]
                if missing_push:
                    errors.append(
                        f"{wf_path}: push.branches missing protected patterns {missing_push!r}"
                    )

    return errors


def validate_myhome_repo(repo_root: Path = REPO_ROOT) -> list[str]:
    """Validate tracked governance invariants inside the MyHOME repository."""
    errors = validate_codeowners_file(repo_root / ".github" / "CODEOWNERS")

    manifest_path = repo_root / "custom_components" / "myhome" / "manifest.json"
    if not manifest_path.is_file():
        errors.append(f"Missing manifest.json: {manifest_path}")
    else:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{manifest_path}: invalid JSON ({exc})")
            manifest = None
        if not isinstance(manifest, dict):
            if manifest is not None:
                errors.append(f"{manifest_path}: expected top-level JSON object")
        else:
            codeowners = manifest.get("codeowners")
            if not isinstance(codeowners, list) or not all(isinstance(c, str) for c in codeowners):
                errors.append(
                    f"{manifest_path}: 'codeowners' must be a list of strings (got {codeowners!r})"
                )
            else:
                missing = [
                    owner for owner in REQUIRED_MANIFEST_CODEOWNERS if owner not in codeowners
                ]
                if missing:
                    errors.append(
                        f"{manifest_path}: missing required codeowners {missing!r} "
                        f"(got {codeowners!r})"
                    )

    wf_dir = repo_root / ".github" / "workflows"
    docs_wf = wf_dir / "docs.yml"
    if not docs_wf.is_file():
        errors.append(f"Missing docs workflow: {docs_wf}")
    else:
        active = _active_lines(docs_wf.read_text(encoding="utf-8"))
        deploy_idx = next(
            (
                idx
                for idx, ln in enumerate(active)
                if any(cmd in ln for cmd in _MIKE_MUTATION_COMMANDS)
            ),
            len(active),
        )
        pre_deploy = active[:deploy_idx]
        if not _has_master_ancestry_guard(pre_deploy):
            errors.append(
                f"{docs_wf}: must verify stable release tag ancestry against origin/master "
                "on an uncommented line before mutating gh-pages with mike"
            )
        if not _has_myhome_version_guard(pre_deploy):
            errors.append(
                f"{docs_wf}: must verify RELEASE_TAG matches manifest.json['version'] "
                "on an uncommented line before mutating gh-pages with mike"
            )

    errors.extend(_validate_required_check_workflows(wf_dir))
    return errors


def _validate_ownd_job_lines(release_wf: Path, label: str, job_lines: list[str]) -> list[str]:
    build_idx = next(
        (
            idx
            for idx, ln in enumerate(job_lines)
            if "python -m build" in ln or "pypa/gh-action-pypi-publish" in ln
        ),
        len(job_lines),
    )
    pre_publish = job_lines[:build_idx]
    errors: list[str] = []
    if not _has_master_ancestry_guard(pre_publish):
        errors.append(
            f"{release_wf} ({label}): must verify release tag ancestry against origin/master "
            "on an uncommented line before build/publish"
        )
    if not _has_ownd_version_guard(pre_publish):
        errors.append(
            f"{release_wf} ({label}): must verify TARGET_TAG matches OWNd.__version__ "
            "(or OWNd/__init__.py) on an uncommented line before build/publish"
        )
    return errors


def validate_ownd_repo(ownd_root: Path) -> list[str]:
    """Validate tracked governance invariants inside a sibling OWNd checkout."""
    errors = validate_codeowners_file(ownd_root / ".github" / "CODEOWNERS")

    release_wf = ownd_root / ".github" / "workflows" / "release.yml"
    if not release_wf.is_file():
        errors.append(f"Missing OWNd release workflow: {release_wf}")
    else:
        wf_text = release_wf.read_text(encoding="utf-8")
        jobs = _split_workflow_jobs(wf_text)
        if not jobs:
            errors.extend(_validate_ownd_job_lines(release_wf, "workflow", _active_lines(wf_text)))
        else:
            publish_jobs = [
                job_id
                for job_id, jlines in jobs.items()
                if any("python -m build" in ln or "pypa/gh-action-pypi-publish" in ln for ln in jlines)
            ]
            target_jobs = list(dict.fromkeys([*(["validate"] if "validate" in jobs else []), *publish_jobs]))
            if not publish_jobs:
                errors.append(
                    f"{release_wf}: jobs mapping must include a PyPI build/publish job"
                )
            for job_id in target_jobs:
                errors.extend(_validate_ownd_job_lines(release_wf, f"job:{job_id}", jobs[job_id]))
    return errors


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _is_owners_team_metadata(team_obj: dict[str, Any]) -> bool:
    if "id" in team_obj and not _is_positive_int(team_obj["id"]):
        return False
    if "slug" in team_obj and team_obj["slug"] != REQUIRED_OWNER_TEAM_SLUG:
        return False
    if "name" in team_obj and team_obj["name"] != REQUIRED_OWNER_TEAM_SLUG:
        return False
    return True


def _is_valid_team_reviewer_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    patterns = entry.get("file_patterns")
    reviewer = entry.get("reviewer")
    return (
        _is_positive_int(entry.get("minimum_approvals", 0))
        and isinstance(patterns, list)
        and "*" in patterns
        and isinstance(reviewer, dict)
        and reviewer.get("type") == "Team"
        and _is_owners_team_metadata(reviewer)
    )


def _is_valid_env_team_reviewer(entry: Any) -> bool:
    if not isinstance(entry, dict) or entry.get("type") != "Team":
        return False
    if "reviewer" not in entry:
        return True
    nested = entry["reviewer"]
    return isinstance(nested, dict) and _is_owners_team_metadata(nested)


def _extract_ref_conditions(
    ruleset: dict[str, Any],
    *,
    label: str,
) -> tuple[set[str], list[str]]:
    errors: list[str] = []
    conditions = ruleset.get("conditions")
    ref_name = conditions.get("ref_name") if isinstance(conditions, dict) else None
    raw_includes = ref_name.get("include") if isinstance(ref_name, dict) else None
    if isinstance(raw_includes, list) and all(isinstance(x, str) for x in raw_includes):
        includes = set(raw_includes)
    else:
        includes = set()
        if isinstance(raw_includes, list):
            errors.append(f"{label} ref_name.include must contain only strings")

    raw_excludes = ref_name.get("exclude", []) if isinstance(ref_name, dict) else None
    if not isinstance(raw_excludes, list) or raw_excludes != []:
        errors.append(f"{label} ref_name.exclude must be empty (got {raw_excludes!r})")
    return includes, errors


def _extract_rules_by_type(ruleset: dict[str, Any], *, label: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    errors: list[str] = []
    raw_rules = ruleset.get("rules")
    rules_list = raw_rules if isinstance(raw_rules, list) else []
    rules_by_type: dict[str, dict[str, Any]] = {}
    for item in rules_list:
        if isinstance(item, dict) and isinstance(item.get("type"), str):
            rules_by_type[item["type"]] = item
        else:
            errors.append(f"{label} rules entries must be objects with string 'type'")
    return rules_by_type, errors


def validate_branch_ruleset(ruleset: dict[str, Any]) -> list[str]:
    """Validate a GitHub `protected-branches` repository ruleset payload."""
    errors: list[str] = []
    if ruleset.get("target") != "branch":
        errors.append(f"Branch ruleset target must be 'branch' (got {ruleset.get('target')!r})")
    if ruleset.get("enforcement") != "active":
        errors.append(
            f"Branch ruleset enforcement must be 'active' (got {ruleset.get('enforcement')!r})"
        )
    if ruleset.get("bypass_actors") != []:
        errors.append(
            f"Branch ruleset bypass_actors must be empty (got {ruleset.get('bypass_actors')!r})"
        )

    includes, cond_errors = _extract_ref_conditions(ruleset, label="Branch ruleset")
    errors.extend(cond_errors)
    missing_refs = [ref for ref in REQUIRED_PROTECTED_REFS if ref not in includes]
    if missing_refs:
        errors.append(f"Branch ruleset missing protected ref patterns: {missing_refs!r}")

    rules_by_type, rule_errors = _extract_rules_by_type(ruleset, label="Branch ruleset")
    errors.extend(rule_errors)
    for required_rule in ("deletion", "non_fast_forward", "pull_request", "required_status_checks"):
        if required_rule not in rules_by_type:
            errors.append(f"Branch ruleset missing required rule type {required_rule!r}")

    raw_pr_params = rules_by_type.get("pull_request", {}).get("parameters")
    pr_params = raw_pr_params if isinstance(raw_pr_params, dict) else {}
    if not _is_positive_int(pr_params.get("required_approving_review_count", 0)):
        errors.append("pull_request.required_approving_review_count must be >= 1")
    for flag in (
        "dismiss_stale_reviews_on_push",
        "require_code_owner_review",
        "require_last_push_approval",
        "required_review_thread_resolution",
        "require_extra_approval_for_unattributed_changes",
    ):
        if pr_params.get(flag) is not True:
            errors.append(f"pull_request.{flag} must be True (got {pr_params.get(flag)!r})")

    reviewers = pr_params.get("required_reviewers")
    if not isinstance(reviewers, list) or not any(
        _is_valid_team_reviewer_entry(entry) for entry in reviewers
    ):
        errors.append(
            "pull_request.required_reviewers must require >= 1 approval from the Owners Team on '*'"
        )

    raw_rsc_params = rules_by_type.get("required_status_checks", {}).get("parameters")
    rsc_params = raw_rsc_params if isinstance(raw_rsc_params, dict) else {}
    checks = rsc_params.get("required_status_checks")
    if (
        not isinstance(checks, list)
        or not checks
        or not all(
            isinstance(c, dict) and isinstance(c.get("context"), str) and bool(c["context"].strip())
            for c in checks
        )
    ):
        errors.append("required_status_checks must list at least one required CI check")
    else:
        present_contexts = {c["context"] for c in checks}
        source = ruleset.get("source")
        expected_checks = (
            REQUIRED_MYHOME_STATUS_CHECKS
            if source == "OpenWebNet-HA/MyHOME"
            else REQUIRED_OWND_STATUS_CHECKS
            if source == "OpenWebNet-HA/OWNd"
            else ()
        )
        missing_checks = [ctx for ctx in expected_checks if ctx not in present_contexts]
        if missing_checks:
            errors.append(
                f"Branch ruleset for {source} missing required status checks: {missing_checks!r}"
            )

    return errors


def validate_gh_pages_ruleset(ruleset: dict[str, Any]) -> list[str]:
    """Validate MyHOME's `gh-pages-integrity` branch ruleset payload."""
    errors: list[str] = []
    if ruleset.get("target") != "branch" or ruleset.get("enforcement") != "active":
        errors.append("gh-pages ruleset must target 'branch' with enforcement 'active'")
    if ruleset.get("bypass_actors") != []:
        errors.append("gh-pages ruleset bypass_actors must be empty")

    includes, cond_errors = _extract_ref_conditions(ruleset, label="gh-pages ruleset")
    errors.extend(cond_errors)
    if "refs/heads/gh-pages" not in includes:
        errors.append("gh-pages ruleset must protect 'refs/heads/gh-pages'")

    rules_by_type, rule_errors = _extract_rules_by_type(ruleset, label="gh-pages ruleset")
    errors.extend(rule_errors)
    for required_rule in ("deletion", "non_fast_forward"):
        if required_rule not in rules_by_type:
            errors.append(f"gh-pages ruleset missing {required_rule!r} protection")
    return errors


def validate_tag_ruleset(ruleset: dict[str, Any]) -> list[str]:
    """Validate an immutable `release-tags` repository ruleset payload."""
    errors: list[str] = []
    if ruleset.get("target") != "tag" or ruleset.get("enforcement") != "active":
        errors.append("Tag ruleset must target 'tag' with enforcement 'active'")
    if ruleset.get("bypass_actors") != []:
        errors.append("Tag ruleset bypass_actors must be empty")

    includes, cond_errors = _extract_ref_conditions(ruleset, label="Tag ruleset")
    errors.extend(cond_errors)
    if "~ALL" not in includes:
        errors.append("Tag ruleset must protect '~ALL' tags")

    rules_by_type, rule_errors = _extract_rules_by_type(ruleset, label="Tag ruleset")
    errors.extend(rule_errors)
    for required_rule in ("deletion", "non_fast_forward"):
        if required_rule not in rules_by_type:
            errors.append(f"Tag ruleset missing {required_rule!r} protection")
    return errors


def validate_pypi_environment(env_payload: dict[str, Any]) -> list[str]:
    """Validate OWNd's `pypi` GitHub Environment payload enforces non-self-review."""
    errors: list[str] = []
    if env_payload.get("can_admins_bypass") is not False:
        errors.append("pypi environment must set can_admins_bypass=False")

    branch_policy = env_payload.get("deployment_branch_policy")
    if not isinstance(branch_policy, dict) or branch_policy.get("custom_branch_policies") is not True:
        errors.append("pypi environment must enforce custom_branch_policies=True")

    raw_rules = env_payload.get("protection_rules")
    rules = raw_rules if isinstance(raw_rules, list) else []
    reviewer_rules = [
        r for r in rules if isinstance(r, dict) and r.get("type") == "required_reviewers"
    ]
    if not reviewer_rules:
        errors.append("pypi environment must configure required_reviewers")
    else:
        for rule in reviewer_rules:
            if rule.get("prevent_self_review") is not True:
                errors.append(
                    "pypi environment required_reviewers must enable prevent_self_review=True"
                )
            reviewers = rule.get("reviewers")
            if not isinstance(reviewers, list) or not any(
                _is_valid_env_team_reviewer(rv) for rv in reviewers
            ):
                errors.append(
                    "pypi environment required_reviewers must require the 'owners' Team"
                )

    return errors


_BUNDLE_SINGULAR_VALIDATORS.update(
    {
        "branch_ruleset": validate_branch_ruleset,
        "gh_pages_ruleset": validate_gh_pages_ruleset,
        "tag_ruleset": validate_tag_ruleset,
        "pypi_environment": validate_pypi_environment,
    }
)
_BUNDLE_PLURAL_VALIDATORS.update(
    {
        "branch_rulesets": validate_branch_ruleset,
        "gh_pages_rulesets": validate_gh_pages_ruleset,
        "tag_rulesets": validate_tag_ruleset,
        "pypi_environments": validate_pypi_environment,
    }
)


def _validate_single_snapshot_object(label: str, payload: dict[str, Any]) -> list[str]:
    bundle_keys = set(_BUNDLE_SINGULAR_VALIDATORS) | set(_BUNDLE_PLURAL_VALIDATORS)
    if bundle_keys & set(payload):
        errors: list[str] = []
        unknown = sorted(set(payload) - bundle_keys - _BUNDLE_METADATA_KEYS)
        if unknown:
            errors.append(f"{label}: unknown snapshot bundle key(s): {unknown!r}")
        for key, validator in _BUNDLE_SINGULAR_VALIDATORS.items():
            if key not in payload:
                continue
            item = payload[key]
            if not isinstance(item, dict):
                errors.append(f"{label}[{key}]: expected JSON object")
            else:
                errors.extend(f"{label}[{key}]: {err}" for err in validator(item))
        for key, validator in _BUNDLE_PLURAL_VALIDATORS.items():
            if key not in payload:
                continue
            items = payload[key]
            if not isinstance(items, list) or not items or not all(isinstance(x, dict) for x in items):
                errors.append(f"{label}[{key}]: expected non-empty list of JSON objects")
            else:
                for idx, item in enumerate(items):
                    errors.extend(
                        f"{label}[{key}][{idx}]: {err}" for err in validator(item)
                    )
        return errors

    if (
        payload.get("target") in ("branch", "tag")
        and "rules" not in payload
        and "conditions" not in payload
        and "_links" in payload
    ):
        return [
            f"{label}: summary ruleset from '/rulesets' list endpoint omits 'rules', "
            "'conditions', and 'bypass_actors'; fetch '/rulesets/{id}' detail JSON instead"
        ]

    if payload.get("name") == "gh-pages-integrity":
        return [f"{label}: {err}" for err in validate_gh_pages_ruleset(payload)]
    if payload.get("name") == "release-tags" or payload.get("target") == "tag":
        return [f"{label}: {err}" for err in validate_tag_ruleset(payload)]
    if payload.get("name") == "protected-branches" or payload.get("target") == "branch":
        return [f"{label}: {err}" for err in validate_branch_ruleset(payload)]
    if (
        "protection_rules" in payload
        or "can_admins_bypass" in payload
        or payload.get("name") == "pypi"
    ):
        return [f"{label}: {err}" for err in validate_pypi_environment(payload)]

    return [
        f"{label}: unrecognized snapshot payload (expected branch/gh-pages/tag ruleset, "
        "pypi environment, or bundle mapping branch_ruleset/gh_pages_ruleset/tag_ruleset/pypi_environment)"
    ]


def validate_live_snapshot(snapshot_path: Path) -> list[str]:
    """Validate a saved GitHub REST API JSON snapshot (object, non-empty list, or bundle)."""
    if not snapshot_path.is_file():
        return [f"Missing --live-json snapshot file: {snapshot_path}"]

    try:
        payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{snapshot_path}: invalid JSON ({exc})"]

    if isinstance(payload, list):
        if not payload or not all(isinstance(item, dict) for item in payload):
            return [f"{snapshot_path}: expected non-empty JSON list of snapshot objects"]
        errors: list[str] = []
        for idx, item in enumerate(payload):
            errors.extend(_validate_single_snapshot_object(f"{snapshot_path}[{idx}]", item))
        return errors

    if not isinstance(payload, dict):
        return [
            f"{snapshot_path}: expected top-level JSON object or list, got {type(payload).__name__}"
        ]

    return _validate_single_snapshot_object(str(snapshot_path), payload)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ownd-dir",
        type=Path,
        default=None,
        help="Optional path to sibling OWNd checkout to validate alongside MyHOME.",
    )
    parser.add_argument(
        "--live-json",
        type=Path,
        action="append",
        default=None,
        metavar="PATH",
        help=(
            "Optional path to a saved GitHub REST API ruleset/environment JSON snapshot "
            "(object, non-empty list, or bundle dict); may be passed multiple times."
        ),
    )
    args = parser.parse_args(argv)

    errors = validate_myhome_repo(REPO_ROOT)
    if args.ownd_dir is not None:
        errors.extend(validate_ownd_repo(args.ownd_dir))
    if args.live_json:
        for snapshot_path in args.live_json:
            errors.extend(validate_live_snapshot(snapshot_path))

    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1

    print("PASS: Compulsory non-author Owner governance invariants verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
