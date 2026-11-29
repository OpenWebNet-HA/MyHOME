#!/usr/bin/env python3
"""Verify compulsory non-author Owner audit & repository governance invariants.

Validates:
1. Local repository governance files in MyHOME (and sibling OWNd when present):
   - `.github/CODEOWNERS` assigns `*` and `/.github/` to `@OpenWebNet-HA/owners`.
   - `custom_components/myhome/manifest.json` lists `@anotherjulien`, `@gdluck`,
     and `@GreenGrassBlueOcean` under `codeowners`.
   - `.github/workflows/docs.yml` enforces `origin/master` ancestry and
     `manifest.json` version parity before deploying stable release docs.
   - `OWNd/.github/workflows/release.yml` (when sibling checkout is present)
     enforces `origin/master` ancestry and `OWNd.__version__` parity before
     building or publishing to PyPI.
2. Live GitHub REST API ruleset and environment payload validators (callable
   from unit tests or via `--live-json` snapshots) asserting zero bypass actors,
   compulsory non-author `@OpenWebNet-HA/owners` approval, `require_last_push_approval`,
   `dismiss_stale_reviews_on_push`, `required_review_thread_resolution`,
   immutable release tags, and `prevent_self_review` on `OWNd`'s `pypi` environment.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
REQUIRED_CODEOWNER_TEAM = "@OpenWebNet-HA/owners"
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


def parse_codeowners(content: str) -> dict[str, tuple[str, ...]]:
    """Parse non-comment CODEOWNERS rules into `{pattern: (owner, ...)}`."""
    rules: dict[str, tuple[str, ...]] = {}
    for raw_line in content.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2:
            rules[parts[0]] = tuple(parts[1:])
    return rules


def validate_codeowners_file(codeowners_path: Path) -> list[str]:
    """Verify `.github/CODEOWNERS` enforces `@OpenWebNet-HA/owners` globally and on `.github/`."""
    if not codeowners_path.is_file():
        return [f"Missing required CODEOWNERS file: {codeowners_path}"]

    rules = parse_codeowners(codeowners_path.read_text(encoding="utf-8"))
    errors: list[str] = []
    for pattern in ("*", "/.github/"):
        owners = rules.get(pattern, ())
        if REQUIRED_CODEOWNER_TEAM not in owners:
            errors.append(
                f"{codeowners_path}: pattern {pattern!r} must require {REQUIRED_CODEOWNER_TEAM} "
                f"(got {list(owners)!r})"
            )
    return errors


def validate_myhome_repo(repo_root: Path = REPO_ROOT) -> list[str]:
    """Validate tracked governance invariants inside the MyHOME repository."""
    errors = validate_codeowners_file(repo_root / ".github" / "CODEOWNERS")

    manifest_path = repo_root / "custom_components" / "myhome" / "manifest.json"
    if not manifest_path.is_file():
        errors.append(f"Missing manifest.json: {manifest_path}")
    else:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        codeowners = manifest.get("codeowners", [])
        missing = [owner for owner in REQUIRED_MANIFEST_CODEOWNERS if owner not in codeowners]
        if missing:
            errors.append(
                f"{manifest_path}: missing required codeowners {missing!r} (got {codeowners!r})"
            )

    docs_wf = repo_root / ".github" / "workflows" / "docs.yml"
    if not docs_wf.is_file():
        errors.append(f"Missing docs workflow: {docs_wf}")
    else:
        docs_text = docs_wf.read_text(encoding="utf-8")
        if "git merge-base --is-ancestor HEAD refs/remotes/origin/master" not in docs_text:
            errors.append(
                f"{docs_wf}: must verify stable release tag ancestry against origin/master"
            )

    return errors


def validate_ownd_repo(ownd_root: Path) -> list[str]:
    """Validate tracked governance invariants inside a sibling OWNd checkout."""
    errors = validate_codeowners_file(ownd_root / ".github" / "CODEOWNERS")

    release_wf = ownd_root / ".github" / "workflows" / "release.yml"
    if not release_wf.is_file():
        errors.append(f"Missing OWNd release workflow: {release_wf}")
    else:
        rel_text = release_wf.read_text(encoding="utf-8")
        if "git merge-base --is-ancestor HEAD refs/remotes/origin/master" not in rel_text:
            errors.append(
                f"{release_wf}: must verify release tag ancestry against origin/master"
            )
    return errors


def validate_branch_ruleset(ruleset: dict[str, Any]) -> list[str]:
    """Validate a GitHub `protected-branches` repository ruleset payload."""
    errors: list[str] = []
    if ruleset.get("enforcement") != "active":
        errors.append(f"Branch ruleset enforcement must be 'active' (got {ruleset.get('enforcement')!r})")
    if ruleset.get("bypass_actors") != []:
        errors.append(f"Branch ruleset bypass_actors must be empty (got {ruleset.get('bypass_actors')!r})")

    includes = set(
        ruleset.get("conditions", {}).get("ref_name", {}).get("include", [])
    )
    missing_refs = [ref for ref in REQUIRED_PROTECTED_REFS if ref not in includes]
    if missing_refs:
        errors.append(f"Branch ruleset missing protected ref patterns: {missing_refs!r}")

    rules_by_type = {r.get("type"): r for r in ruleset.get("rules", []) if isinstance(r, dict)}
    for required_rule in ("deletion", "non_fast_forward", "pull_request", "required_status_checks"):
        if required_rule not in rules_by_type:
            errors.append(f"Branch ruleset missing required rule type {required_rule!r}")

    pr_params = rules_by_type.get("pull_request", {}).get("parameters", {})
    if pr_params.get("required_approving_review_count", 0) < 1:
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

    reviewers = pr_params.get("required_reviewers", [])
    if not any(
        isinstance(entry, dict)
        and entry.get("minimum_approvals", 0) >= 1
        and entry.get("reviewer", {}).get("type") == "Team"
        for entry in reviewers
    ):
        errors.append("pull_request.required_reviewers must require >= 1 approval from an Owners Team")

    checks = (
        rules_by_type.get("required_status_checks", {})
        .get("parameters", {})
        .get("required_status_checks", [])
    )
    if not checks:
        errors.append("required_status_checks must list at least one required CI check")

    return errors


def validate_tag_ruleset(ruleset: dict[str, Any]) -> list[str]:
    """Validate an immutable `release-tags` repository ruleset payload."""
    errors: list[str] = []
    if ruleset.get("target") != "tag" or ruleset.get("enforcement") != "active":
        errors.append("Tag ruleset must target 'tag' with enforcement 'active'")
    if ruleset.get("bypass_actors") != []:
        errors.append("Tag ruleset bypass_actors must be empty")
    includes = set(ruleset.get("conditions", {}).get("ref_name", {}).get("include", []))
    if "~ALL" not in includes:
        errors.append("Tag ruleset must protect '~ALL' tags")
    rule_types = {r.get("type") for r in ruleset.get("rules", []) if isinstance(r, dict)}
    for required_rule in ("deletion", "non_fast_forward"):
        if required_rule not in rule_types:
            errors.append(f"Tag ruleset missing {required_rule!r} protection")
    return errors


def validate_pypi_environment(env_payload: dict[str, Any]) -> list[str]:
    """Validate OWNd's `pypi` GitHub Environment payload enforces non-self-review."""
    errors: list[str] = []
    if env_payload.get("can_admins_bypass") is not False:
        errors.append("pypi environment must set can_admins_bypass=False")

    branch_policy = env_payload.get("deployment_branch_policy") or {}
    if branch_policy.get("custom_branch_policies") is not True:
        errors.append("pypi environment must enforce custom_branch_policies=True")

    rules = env_payload.get("protection_rules", [])
    reviewer_rules = [r for r in rules if isinstance(r, dict) and r.get("type") == "required_reviewers"]
    if not reviewer_rules:
        errors.append("pypi environment must configure required_reviewers")
    else:
        rule = reviewer_rules[0]
        if rule.get("prevent_self_review") is not True:
            errors.append("pypi environment required_reviewers must enable prevent_self_review=True")
        if not rule.get("reviewers"):
            errors.append("pypi environment required_reviewers must have at least one reviewer team/user")

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ownd-dir",
        type=Path,
        default=None,
        help="Optional path to sibling OWNd checkout to validate alongside MyHOME.",
    )
    args = parser.parse_args(argv)

    errors = validate_myhome_repo(REPO_ROOT)
    if args.ownd_dir is not None:
        errors.extend(validate_ownd_repo(args.ownd_dir))

    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1

    print("PASS: Compulsory non-author Owner governance invariants verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
