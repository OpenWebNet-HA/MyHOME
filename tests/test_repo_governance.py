"""Tests for compulsory non-author Owner governance invariants (`verify_repo_governance.py`)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from scripts.verify_repo_governance import (
    BRANCH_FILTERED_REQUIRED_WORKFLOWS,
    REPO_ROOT,
    REQUIRED_CHECK_WORKFLOWS,
    REQUIRED_MYHOME_STATUS_CHECKS,
    REQUIRED_OWND_STATUS_CHECKS,
    REQUIRED_WORKFLOW_BRANCH_PATTERNS,
    _extract_workflow_on_events,
    _has_master_ancestry_guard,
    _strip_yaml_shell_comment,
    main,
    parse_codeowners,
    validate_branch_ruleset,
    validate_codeowners_file,
    validate_gh_pages_ruleset,
    validate_live_snapshot,
    validate_myhome_repo,
    validate_ownd_repo,
    validate_pypi_environment,
    validate_tag_ruleset,
)

VALID_DOCS_WF = (
    "if ! git merge-base --is-ancestor HEAD refs/remotes/origin/master; then\n"
    "  exit 1\n"
    "fi\n"
    'python -c \'import json, os, sys; tag = os.environ["RELEASE_TAG"].removeprefix("v"); '
    'ver = json.load(open("custom_components/myhome/manifest.json", encoding="utf-8"))["version"]; '
    'sys.exit(0 if tag == ver else "mismatch")\'\n'
    "mike deploy --push --update-aliases -F mkdocs.yml 2.0 latest\n"
)

VALID_OWND_RELEASE_WF = (
    "if ! git merge-base --is-ancestor HEAD refs/remotes/origin/master; then\n"
    "  exit 1\n"
    "fi\n"
    'python -c \'import os, sys, OWNd; tag = os.environ["TARGET_TAG"].removeprefix("v"); '
    'sys.exit(0 if tag == OWNd.__version__ else "mismatch")\'\n'
    "python -m build --outdir dist\n"
)


def _valid_branch_ruleset(source: str | None = None) -> dict[str, Any]:
    checks = (
        REQUIRED_MYHOME_STATUS_CHECKS
        if source == "OpenWebNet-HA/MyHOME"
        else REQUIRED_OWND_STATUS_CHECKS
        if source == "OpenWebNet-HA/OWNd"
        else ("validate",)
    )
    payload: dict[str, Any] = {
        "name": "protected-branches",
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {
            "ref_name": {
                "include": [
                    "~DEFAULT_BRANCH",
                    "refs/heads/main",
                    "refs/heads/v2-*",
                    "refs/heads/release/*",
                    "refs/heads/chore/release-*",
                ],
                "exclude": [],
            }
        },
        "rules": [
            {"type": "deletion"},
            {"type": "non_fast_forward"},
            {
                "type": "pull_request",
                "parameters": {
                    "required_approving_review_count": 1,
                    "dismiss_stale_reviews_on_push": True,
                    "require_code_owner_review": True,
                    "require_last_push_approval": True,
                    "required_review_thread_resolution": True,
                    "require_extra_approval_for_unattributed_changes": True,
                    "required_reviewers": [
                        {
                            "file_patterns": ["*"],
                            "minimum_approvals": 1,
                            "reviewer": {"id": 20924690, "type": "Team"},
                        }
                    ],
                },
            },
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": False,
                    "do_not_enforce_on_create": True,
                    "required_status_checks": [
                        {"context": ctx, "integration_id": 15368} for ctx in checks
                    ],
                },
            },
        ],
    }
    if source is not None:
        payload["source"] = source
    return payload


def _valid_gh_pages_ruleset() -> dict[str, Any]:
    return {
        "name": "gh-pages-integrity",
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": ["refs/heads/gh-pages"], "exclude": []}},
        "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}],
    }


def _valid_tag_ruleset() -> dict[str, Any]:
    return {
        "name": "release-tags",
        "target": "tag",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": ["~ALL"], "exclude": []}},
        "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}],
    }


def _valid_pypi_environment() -> dict[str, Any]:
    return {
        "name": "pypi",
        "can_admins_bypass": False,
        "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
        "protection_rules": [
            {
                "type": "required_reviewers",
                "prevent_self_review": True,
                "reviewers": [
                    {
                        "type": "Team",
                        "reviewer": {"id": 20924690, "slug": "owners", "name": "owners"},
                    }
                ],
            }
        ],
    }


def _populate_valid_myhome_workflows(wf_dir: Path) -> None:
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "docs.yml").write_text(VALID_DOCS_WF, encoding="utf-8")
    branches_inline = '[main, master, "v2-*", "release/*", "chore/release-*"]'
    for wf_name in REQUIRED_CHECK_WORKFLOWS:
        if wf_name in BRANCH_FILTERED_REQUIRED_WORKFLOWS:
            content = (
                f"on:\n  push:\n    branches: {branches_inline}\n"
                f"  pull_request:\n    branches: {branches_inline}\njobs: {{}}\n"
            )
        else:
            content = (
                'on:\n  push:\n    branches: [main, master, "v2-*"]\n  pull_request:\njobs: {}\n'
            )
        (wf_dir / wf_name).write_text(content, encoding="utf-8")


def test_myhome_repo_governance_passes_on_live_checkout() -> None:
    """Verify the checked-in MyHOME CODEOWNERS, manifest.json, docs.yml, and CI workflows pass."""
    assert validate_myhome_repo(REPO_ROOT) == []
    assert main([]) == 0

    docs_text = (REPO_ROOT / ".github" / "workflows" / "docs.yml").read_text(encoding="utf-8")
    assert '.removeprefix("v")' in docs_text
    assert '.lstrip("v")' not in docs_text

    qs_text = (REPO_ROOT / ".github" / "workflows" / "quality-scale.yml").read_text(encoding="utf-8")
    assert "--update-readme" not in qs_text
    assert "id: audit" not in qs_text

    tc_text = (REPO_ROOT / ".github" / "workflows" / "test-coverage.yaml").read_text(
        encoding="utf-8"
    )
    assert "update_readme_coverage.py" not in tc_text
    assert "verify_ownd_coverage.py" in tc_text

    for wf_name in BRANCH_FILTERED_REQUIRED_WORKFLOWS:
        events = _extract_workflow_on_events(
            (REPO_ROOT / ".github" / "workflows" / wf_name).read_text(encoding="utf-8")
        )
        for pattern in REQUIRED_WORKFLOW_BRANCH_PATTERNS:
            assert pattern in events["push"]["branches"], (wf_name, pattern)
            assert pattern in events["pull_request"]["branches"], (wf_name, pattern)


def test_codeowners_validator_rejects_unowning_dilution_and_overrides(tmp_path: Path) -> None:
    """Verify CODEOWNERS rejects ownerless lines, OR-owners, overrides, inline #, and bad syntax."""
    assert validate_codeowners_file(tmp_path / "CODEOWNERS") != []

    co = tmp_path / ".github" / "CODEOWNERS"
    co.parent.mkdir(parents=True)

    # Wrong owner + missing /.github/
    co.write_text("# comment only\n* @someone-else\n", encoding="utf-8")
    assert parse_codeowners(co.read_text(encoding="utf-8")) == {"*": ("@someone-else",)}
    errs = validate_codeowners_file(co)
    assert len(errs) == 2

    # Empty / comment-only file
    co.write_text("# comment only\n\n", encoding="utf-8")
    assert len(validate_codeowners_file(co)) == 2

    # Trailing ownerless unowning rule (previously ignored when len(parts) < 2)
    co.write_text(
        "* @OpenWebNet-HA/owners\n/.github/ @OpenWebNet-HA/owners\n/.github/workflows/\n",
        encoding="utf-8",
    )
    assert parse_codeowners(co.read_text(encoding="utf-8"))["/.github/workflows/"] == ()
    errs = validate_codeowners_file(co)
    assert any("no owners" in e for e in errs)

    # Trailing last-match-wins override to another actor
    co.write_text(
        "* @OpenWebNet-HA/owners\n/.github/ @OpenWebNet-HA/owners\n** @someone\n",
        encoding="utf-8",
    )
    assert any("exclusively" in e for e in validate_codeowners_file(co))

    # OR-owner dilution on a single rule
    co.write_text(
        "* @OpenWebNet-HA/owners @non-owner\n/.github/ @OpenWebNet-HA/owners\n",
        encoding="utf-8",
    )
    assert any("OR-owners" in e for e in validate_codeowners_file(co))

    # Inline `#` comment on a rule line (rejected by GitHub's /codeowners/errors parser)
    co.write_text(
        "* @OpenWebNet-HA/owners # inline comment\n/.github/ @OpenWebNet-HA/owners\n",
        encoding="utf-8",
    )
    assert validate_codeowners_file(co) != []

    # Unsupported `!` negation, `[Section]`, and `^[Section]` syntax
    co.write_text(
        "* @OpenWebNet-HA/owners\n/.github/ @OpenWebNet-HA/owners\n"
        "!README.md @OpenWebNet-HA/owners\n[Section]\n^[OptionalSection] @OpenWebNet-HA/owners\n",
        encoding="utf-8",
    )
    syntax_errs = validate_codeowners_file(co)
    assert len(syntax_errs) == 3

    # Escaped space in pattern with exclusive `@OpenWebNet-HA/owners` is valid
    co.write_text(
        "* @OpenWebNet-HA/owners\n/.github/ @OpenWebNet-HA/owners\ndocs/my\\ file.md @OpenWebNet-HA/owners\n",
        encoding="utf-8",
    )
    assert validate_codeowners_file(co) == []


def test_ancestry_and_version_guard_bypass_resistance() -> None:
    """Verify ancestry helper blocks `if false`, `set +e`, and unclosed `if`, while allowing valid forms."""
    cmd = "git merge-base --is-ancestor HEAD refs/remotes/origin/master"
    assert _has_master_ancestry_guard([cmd]) is True
    assert _has_master_ancestry_guard([f"run: {cmd}"]) is True
    assert _has_master_ancestry_guard([f"- run: {cmd} || exit 1"]) is True
    assert _has_master_ancestry_guard([f"if ! {cmd}; then exit 1; fi"]) is True
    assert _has_master_ancestry_guard([f"if ! {cmd}; then echo bad; fi"]) is False
    assert _has_master_ancestry_guard(["if false; then", cmd, "fi"]) is False
    assert _has_master_ancestry_guard(["set +e", cmd]) is False
    assert _has_master_ancestry_guard(["set +e", "set -e", cmd]) is True
    assert (
        _has_master_ancestry_guard(
            [f"if ! {cmd}; then", "if [ -n \"$X\" ]; then", "echo nested", "fi", "exit 1", "fi"]
        )
        is True
    )
    assert _has_master_ancestry_guard([f"if ! {cmd}; then", "echo unclosed", "exit 1"]) is False
    assert _has_master_ancestry_guard([f"if ! {cmd}; then", "echo no-exit", "fi"]) is False


def test_codeowners_and_repo_validators_catch_drift(tmp_path: Path) -> None:
    """Verify missing files, commented-out ancestry, spoofed version parity, and workflow deadlocks fail."""
    empty_errs = validate_myhome_repo(tmp_path)
    assert any("Missing manifest.json" in e for e in empty_errs)
    assert any("Missing docs workflow" in e for e in empty_errs)
    assert any("Missing required status-check workflow" in e for e in empty_errs)

    co_path = tmp_path / ".github" / "CODEOWNERS"
    co_path.parent.mkdir(parents=True, exist_ok=True)
    co_path.write_text("* @OpenWebNet-HA/owners\n/.github/ @OpenWebNet-HA/owners\n", encoding="utf-8")

    manifest_dir = tmp_path / "custom_components" / "myhome"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.json").write_text(
        json.dumps({"codeowners": ["@anotherjulien", "@GreenGrassBlueOcean"]}),
        encoding="utf-8",
    )
    wf_dir = tmp_path / ".github" / "workflows"
    _populate_valid_myhome_workflows(wf_dir)

    # Commented-out, `|| true`, or non-exiting `if ! git merge-base` ancestry check must all fail
    (wf_dir / "docs.yml").write_text(
        "# git merge-base --is-ancestor HEAD refs/remotes/origin/master\n"
        "true # git merge-base --is-ancestor HEAD refs/remotes/origin/master\n"
        "git merge-base --is-ancestor HEAD refs/remotes/origin/master || true\n"
        "if ! git merge-base --is-ancestor HEAD refs/remotes/origin/master; then\n"
        "  echo warn-only\n"
        "fi\n",
        encoding="utf-8",
    )
    repo_errs = validate_myhome_repo(tmp_path)
    assert any("@gdluck" in err for err in repo_errs)
    assert any("ancestry" in err for err in repo_errs)
    assert any("manifest.json['version']" in err for err in repo_errs)

    # Malformed manifest.json, top-level JSON list, and string `codeowners` (substring spoof) fail
    (manifest_dir / "manifest.json").write_text("{bad-json", encoding="utf-8")
    assert any("invalid JSON" in err for err in validate_myhome_repo(tmp_path))
    (manifest_dir / "manifest.json").write_text("[]", encoding="utf-8")
    assert any("expected top-level JSON object" in err for err in validate_myhome_repo(tmp_path))
    (manifest_dir / "manifest.json").write_text(
        json.dumps({"codeowners": "@anotherjulien @gdluck @GreenGrassBlueOcean"}),
        encoding="utf-8",
    )
    assert any("list of strings" in err for err in validate_myhome_repo(tmp_path))

    # Restore valid manifest; test spoofed version guards (`|| true`, unconditional `sys.exit(0)`, `set +e`, `- run: mike deploy`)
    (manifest_dir / "manifest.json").write_text(
        json.dumps({"codeowners": ["@anotherjulien", "@gdluck", "@GreenGrassBlueOcean"]}),
        encoding="utf-8",
    )
    (wf_dir / "docs.yml").write_text(
        "- run: mike deploy --push 2.0 latest\n" + VALID_DOCS_WF,
        encoding="utf-8",
    )
    assert len(validate_myhome_repo(tmp_path)) == 2

    (wf_dir / "docs.yml").write_text(
        "git merge-base --is-ancestor HEAD refs/remotes/origin/master\n"
        'python -c \'import sys; print("RELEASE_TAG custom_components/myhome/manifest.json", "version"); sys.exit(0)\'\n'
        "python -c 'import os, sys; tag = os.environ[\"RELEASE_TAG\"]; ver = open(\"custom_components/myhome/manifest.json\").read(); sys.exit(0 if tag == ver else \"version\")' || true\n"
        "python -c 'import os, sys; tag = os.environ[\"RELEASE_TAG\"]; ver = open(\"custom_components/myhome/manifest.json\").read(); sys.exit(0 if tag == ver else \"version\");' ; true\n"
        "set +e\n"
        'python -c \'import json, os, sys; tag = os.environ["RELEASE_TAG"]; ver = json.load(open("custom_components/myhome/manifest.json"))["version"]; sys.exit(0 if tag == ver else 1)\'\n',
        encoding="utf-8",
    )
    assert any("manifest.json['version']" in err for err in validate_myhome_repo(tmp_path))

    # Restore valid docs.yml -> passes
    (wf_dir / "docs.yml").write_text(VALID_DOCS_WF, encoding="utf-8")
    assert validate_myhome_repo(tmp_path) == []

    # Required check workflow negative cases: missing `release/*`, `!release/*`, unclosed flow, flow mapping, bad `types`, `paths:`, missing `push`/`pull_request`
    (wf_dir / "pypi_standards.yml").write_text(
        'on:\n  push:\n    branches: [main, master, "v2-*", "release/*", "chore/release-*", "!release/*"]\n'
        "    paths: [\n      custom_components/**\n    ]\n"
        '  pull_request:\n    branches: [main, master, "v2-*", "chore/release-*", "!master"]\n'
        '    paths: ["custom_components/**"]\n'
        "    types: [closed]\n",
        encoding="utf-8",
    )
    (wf_dir / "quality-scale.yml").write_text("on:\n  pull_request:\n", encoding="utf-8")
    (wf_dir / "ownd-smoke.yml").write_text("on:\n  push:\n  pull_request:\n", encoding="utf-8")
    (wf_dir / "strict-typing.yml").write_text(
        "on:\n  pull_request: {branches: [master]}\n",
        encoding="utf-8",
    )
    (wf_dir / "validate.yml").write_text("on: push\n", encoding="utf-8")
    wf_errs = validate_myhome_repo(tmp_path)
    assert any("pull_request.paths is forbidden" in e for e in wf_errs)
    assert any("push._unclosed_flow is forbidden" in e for e in wf_errs)
    assert any("negated push.branches patterns forbidden" in e for e in wf_errs)
    assert any("negated pull_request.branches patterns forbidden" in e for e in wf_errs)
    assert any("pull_request.types must include" in e for e in wf_errs)
    assert any("pull_request._flow_mapping is forbidden" in e for e in wf_errs)
    assert any("pull_request.branches missing" in e and "release/*" in e for e in wf_errs)
    assert any("quality-scale.yml: required check workflow must trigger on 'push'" in e for e in wf_errs)
    assert not any("ownd-smoke.yml" in e for e in wf_errs)
    assert any("must trigger on 'pull_request'" in e for e in wf_errs)

    (wf_dir / "pypi_standards.yml").write_text(
        'on:\n  push:\n    branches: [main, master, "v2-*", "chore/release-*"]\n'
        "  pull_request:\n",
        encoding="utf-8",
    )
    assert any("push.branches missing" in e and "release/*" in e for e in validate_myhome_repo(tmp_path))

    _populate_valid_myhome_workflows(wf_dir)
    assert validate_myhome_repo(tmp_path) == []

    # Sibling OWNd validation: missing files, unguarded `publish` job, missing build/publish job, flat & multi-job valid workflows
    ownd_dir = tmp_path / "OWNd"
    (ownd_dir / ".github" / "workflows").mkdir(parents=True)
    assert main(["--ownd-dir", str(ownd_dir)]) == 1
    (ownd_dir / ".github" / "CODEOWNERS").write_text(
        "* @OpenWebNet-HA/owners\n/.github/ @OpenWebNet-HA/owners\n",
        encoding="utf-8",
    )
    (ownd_dir / ".github" / "workflows" / "release.yml").write_text(
        "# git merge-base --is-ancestor HEAD refs/remotes/origin/master\n"
        "set +e\n"
        'python -c \'import os, sys, OWNd; sys.exit(0 if os.environ["TARGET_TAG"] == OWNd.__version__ else 1)\'\n',
        encoding="utf-8",
    )
    ownd_errs = validate_ownd_repo(ownd_dir)
    assert any("ancestry" in e for e in ownd_errs)
    assert any("OWNd.__version__" in e for e in ownd_errs)

    # Multi-job `release.yml` where `validate` has guards and `publish` omits them MUST fail!
    (ownd_dir / ".github" / "workflows" / "release.yml").write_text(
        "name: Release\n"
        "jobs:\n"
        "  # comment inside jobs\n"
        "  not_a_mapping\n"
        " shallow_line\n"
        "  validate:\n"
        "    steps:\n"
        "      - run: git merge-base --is-ancestor HEAD refs/remotes/origin/master\n"
        '      - run: python -c \'import os, sys, OWNd; sys.exit(0 if os.environ["TARGET_TAG"] == OWNd.__version__ else 1)\'\n'
        "  publish:\n"
        "    steps:\n"
        "      - run: python -m build --outdir dist\n"
        "      - uses: pypa/gh-action-pypi-publish@v1\n"
        "env: {}\n",
        encoding="utf-8",
    )
    unguarded_pub_errs = validate_ownd_repo(ownd_dir)
    assert any("job:publish" in e and "ancestry" in e for e in unguarded_pub_errs)
    assert any("job:publish" in e and "OWNd.__version__" in e for e in unguarded_pub_errs)

    # Multi-job `release.yml` missing any build/publish job fails
    (ownd_dir / ".github" / "workflows" / "release.yml").write_text(
        "jobs:\n"
        "  validate:\n"
        "    steps:\n"
        "      - run: git merge-base --is-ancestor HEAD refs/remotes/origin/master\n"
        '      - run: python -c \'import os, sys, OWNd; sys.exit(0 if os.environ["TARGET_TAG"] == OWNd.__version__ else 1)\'\n',
        encoding="utf-8",
    )
    assert any("must include a PyPI build/publish job" in e for e in validate_ownd_repo(ownd_dir))

    # Multi-job `release.yml` with `OWNd/__init__.py` `__version__` guard in `publish` passes
    (ownd_dir / ".github" / "workflows" / "release.yml").write_text(
        "jobs:\n"
        "  validate:\n"
        "    steps:\n"
        "      - run: git merge-base --is-ancestor HEAD refs/remotes/origin/master\n"
        '      - run: python -c \'import os, sys, OWNd; sys.exit(0 if os.environ["TARGET_TAG"] == OWNd.__version__ else 1)\'\n'
        "  publish:\n"
        "    steps:\n"
        "      - run: |\n"
        "          git merge-base --is-ancestor HEAD refs/remotes/origin/master\n"
        '          python -c \'import os, pathlib, sys; ver = pathlib.Path("OWNd/__init__.py").read_text(); sys.exit(0 if os.environ["TARGET_TAG"] == "__version__" else 1)\'\n'
        "          python -m build --outdir dist\n",
        encoding="utf-8",
    )
    assert validate_ownd_repo(ownd_dir) == []

    (ownd_dir / ".github" / "workflows" / "release.yml").write_text(
        VALID_OWND_RELEASE_WF,
        encoding="utf-8",
    )
    assert validate_ownd_repo(ownd_dir) == []
    assert main(["--ownd-dir", str(ownd_dir)]) == 0


def test_workflow_on_parser_and_comment_stripper_edge_cases() -> None:
    """Verify stdlib YAML `on:` parser and shell/YAML comment stripper handle quotes and inline forms."""
    assert _strip_yaml_shell_comment(r'  echo "keep \"#\" inside" # drop comment') == (
        r'  echo "keep \"#\" inside"'
    )
    assert _strip_yaml_shell_comment("  CLEAN='${RELEASE_TAG#v}' # trailing") == (
        "  CLEAN='${RELEASE_TAG#v}'"
    )
    assert _extract_workflow_on_events("name: x\non: [push, pull_request]\njobs: {}\n") == {
        "push": {},
        "pull_request": {},
    }
    assert _extract_workflow_on_events("on: pull_request\njobs: {}\n") == {"pull_request": {}}
    block_events = _extract_workflow_on_events(
        "name: x\n"
        "env:\n"
        "  PRE_ON: 1\n"
        "on:\n"
        "  bare_token_without_colon\n"
        " single_space_before_event\n"
        "  push:\n"
        "    branches: []\n"
        "  pull_request:\n"
        "   shallow_weird\n"
        "    nested_without_colon\n"
        "    branches: master\n"
        "    types:\n"
        "      - opened\n"
        "      -\n"
        "jobs: {}\n"
    )
    assert block_events["push"]["branches"] == []
    assert block_events["pull_request"]["branches"] == ["master"]
    assert block_events["pull_request"]["types"] == ["opened"]


def test_ruleset_and_environment_validators_enforce_four_eyes_invariants() -> None:
    """Verify branch, gh-pages, tag, and PyPI environment validators reject weakened or malformed configs."""
    assert validate_branch_ruleset(_valid_branch_ruleset()) == []
    assert validate_branch_ruleset(_valid_branch_ruleset("OpenWebNet-HA/MyHOME")) == []
    assert validate_branch_ruleset(_valid_branch_ruleset("OpenWebNet-HA/OWNd")) == []
    assert validate_gh_pages_ruleset(_valid_gh_pages_ruleset()) == []

    # Missing repo-specific required status check context fails
    missing_ctx_myhome = _valid_branch_ruleset("OpenWebNet-HA/MyHOME")
    missing_ctx_myhome["rules"][3]["parameters"]["required_status_checks"].pop()
    assert any(
        "OpenWebNet-HA/MyHOME missing required status checks" in e
        for e in validate_branch_ruleset(missing_ctx_myhome)
    )

    # Unhashable dict/list in `include` or `rules[].type` returns clean errors instead of TypeError
    malformed_branch = _valid_branch_ruleset()
    malformed_branch["conditions"]["ref_name"]["include"] = [{}]
    malformed_branch["rules"] = [{"type": []}]
    malformed_errs = validate_branch_ruleset(malformed_branch)
    assert any("ref_name.include must contain only strings" in e for e in malformed_errs)
    assert any("rules entries must be objects with string 'type'" in e for e in malformed_errs)

    weak_branch = _valid_branch_ruleset()
    weak_branch["target"] = "tag"
    weak_branch["enforcement"] = "evaluate"
    weak_branch["bypass_actors"] = [{"actor_type": "OrganizationAdmin"}]
    weak_branch["conditions"]["ref_name"]["include"] = ["~DEFAULT_BRANCH"]
    weak_branch["conditions"]["ref_name"]["exclude"] = ["refs/heads/master"]
    weak_branch["rules"][2]["parameters"]["required_approving_review_count"] = True
    weak_branch["rules"][2]["parameters"]["require_last_push_approval"] = False
    weak_branch["rules"][2]["parameters"]["required_reviewers"] = [
        "not-a-dict",
        {"file_patterns": ["README.md"], "minimum_approvals": 1, "reviewer": {"type": "Team"}},
        {"file_patterns": ["*"], "minimum_approvals": 1, "reviewer": {"id": 0, "type": "Team"}},
        {
            "file_patterns": ["*"],
            "minimum_approvals": 1,
            "reviewer": {"id": 1, "type": "Team", "slug": "contributors"},
        },
        {
            "file_patterns": ["*"],
            "minimum_approvals": 1,
            "reviewer": {"id": 1, "type": "Team", "name": "contributors"},
        },
    ]
    weak_branch["rules"][3]["parameters"]["required_status_checks"] = [{"context": "  "}]
    branch_errs = validate_branch_ruleset(weak_branch)
    assert any("target must be 'branch'" in err for err in branch_errs)
    assert any("enforcement must be 'active'" in err for err in branch_errs)
    assert any("bypass_actors" in err for err in branch_errs)
    assert any("chore/release-*" in err for err in branch_errs)
    assert any("ref_name.exclude" in err for err in branch_errs)
    assert any("required_approving_review_count" in err for err in branch_errs)
    assert any("require_last_push_approval" in err for err in branch_errs)
    assert any("required_reviewers" in err for err in branch_errs)
    assert any("required_status_checks" in err for err in branch_errs)

    missing_rules_errs = validate_branch_ruleset(
        {"target": "branch", "enforcement": "active", "bypass_actors": [], "rules": []}
    )
    assert any("missing required rule type 'deletion'" in err for err in missing_rules_errs)
    assert any("ref_name.exclude" in err for err in missing_rules_errs)

    # gh-pages ruleset negative paths
    bad_gh_pages = validate_gh_pages_ruleset(
        {"target": "tag", "enforcement": "disabled", "bypass_actors": [1], "rules": []}
    )
    assert any("target 'branch'" in err for err in bad_gh_pages)
    assert any("bypass_actors" in err for err in bad_gh_pages)
    assert any("'refs/heads/gh-pages'" in err for err in bad_gh_pages)
    assert any("'deletion'" in err for err in bad_gh_pages)

    # Tag ruleset: omitted exclude is valid; non-empty exclude or missing rules fail
    valid_tag_no_exclude = {
        "target": "tag",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": ["~ALL"]}},
        "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}],
    }
    assert validate_tag_ruleset(valid_tag_no_exclude) == []
    excluded_tag = _valid_tag_ruleset()
    excluded_tag["conditions"]["ref_name"]["exclude"] = ["~ALL"]
    assert any("ref_name.exclude" in err for err in validate_tag_ruleset(excluded_tag))
    bad_tag_errs = validate_tag_ruleset(
        {"target": "branch", "enforcement": "disabled", "bypass_actors": [1], "rules": []}
    )
    assert any("target 'tag'" in err for err in bad_tag_errs)
    assert any("bypass_actors" in err for err in bad_tag_errs)
    assert any("'~ALL'" in err for err in bad_tag_errs)
    assert any("'deletion'" in err for err in bad_tag_errs)

    # PyPI environment: minimal & full valid dicts, plus non-owners Team slug spoofing
    assert validate_pypi_environment(_valid_pypi_environment()) == []
    minimal_pypi = _valid_pypi_environment()
    minimal_pypi["protection_rules"][0]["reviewers"] = [{"type": "Team"}]
    assert validate_pypi_environment(minimal_pypi) == []

    bad_pypi_1 = validate_pypi_environment({"can_admins_bypass": True, "protection_rules": []})
    assert any("can_admins_bypass=False" in err for err in bad_pypi_1)
    assert any("custom_branch_policies=True" in err for err in bad_pypi_1)
    assert any("configure required_reviewers" in err for err in bad_pypi_1)

    bad_pypi_2 = validate_pypi_environment(
        {
            "can_admins_bypass": False,
            "deployment_branch_policy": {"custom_branch_policies": True},
            "protection_rules": [
                {
                    "type": "required_reviewers",
                    "prevent_self_review": False,
                    "reviewers": [
                        {"type": "User"},
                        {"type": "Team", "reviewer": {"slug": "contributors", "name": "contributors"}},
                    ],
                }
            ],
        }
    )
    assert any("prevent_self_review=True" in err for err in bad_pypi_2)
    assert any("'owners' Team" in err for err in bad_pypi_2)


def test_live_json_cli_and_snapshot_validator(tmp_path: Path) -> None:
    """Verify `--live-json` validates direct ruleset/env snapshots, lists, bundles, and invalid inputs."""
    branch_file = tmp_path / "branch.json"
    gh_pages_file = tmp_path / "gh_pages.json"
    tag_file = tmp_path / "tag.json"
    pypi_file = tmp_path / "pypi.json"
    list_file = tmp_path / "list.json"
    bundle_file = tmp_path / "bundle.json"

    branch_file.write_text(json.dumps(_valid_branch_ruleset("OpenWebNet-HA/MyHOME")), encoding="utf-8")
    gh_pages_file.write_text(json.dumps(_valid_gh_pages_ruleset()), encoding="utf-8")
    tag_file.write_text(json.dumps(_valid_tag_ruleset()), encoding="utf-8")
    pypi_file.write_text(json.dumps(_valid_pypi_environment()), encoding="utf-8")
    list_file.write_text(
        json.dumps(
            [
                _valid_branch_ruleset("OpenWebNet-HA/MyHOME"),
                _valid_gh_pages_ruleset(),
                _valid_tag_ruleset(),
            ]
        ),
        encoding="utf-8",
    )
    bundle_file.write_text(
        json.dumps(
            {
                "repository": "OpenWebNet-HA/MyHOME",
                "branch_ruleset": _valid_branch_ruleset(),
                "branch_rulesets": [_valid_branch_ruleset()],
                "gh_pages_ruleset": _valid_gh_pages_ruleset(),
                "gh_pages_rulesets": [_valid_gh_pages_ruleset()],
                "tag_ruleset": _valid_tag_ruleset(),
                "tag_rulesets": [_valid_tag_ruleset()],
                "pypi_environment": _valid_pypi_environment(),
                "pypi_environments": [_valid_pypi_environment()],
            }
        ),
        encoding="utf-8",
    )

    assert (
        main(
            [
                "--live-json",
                str(branch_file),
                "--live-json",
                str(gh_pages_file),
                "--live-json",
                str(tag_file),
                "--live-json",
                str(pypi_file),
                "--live-json",
                str(list_file),
            ]
        )
        == 0
    )
    assert main(["--live-json", str(bundle_file)]) == 0

    # CLI `--help` documents `--live-json` and runs via pure stdlib subprocess (`-S`)
    help_proc = subprocess.run(
        [sys.executable, "-S", str(REPO_ROOT / "scripts" / "verify_repo_governance.py"), "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--live-json" in help_proc.stdout

    # Negative snapshot cases
    assert any("Missing --live-json" in e for e in validate_live_snapshot(tmp_path / "nope.json"))

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not-json", encoding="utf-8")
    assert any("invalid JSON" in e for e in validate_live_snapshot(corrupt))

    arr = tmp_path / "arr.json"
    arr.write_text("[]", encoding="utf-8")
    assert any("expected non-empty JSON list" in e for e in validate_live_snapshot(arr))

    scalar = tmp_path / "scalar.json"
    scalar.write_text("42", encoding="utf-8")
    assert any("expected top-level JSON object or list" in e for e in validate_live_snapshot(scalar))

    summary_list = tmp_path / "summary.json"
    summary_list.write_text(
        json.dumps([{"id": 23329570, "name": "protected-branches", "target": "branch", "_links": {}}]),
        encoding="utf-8",
    )
    assert any("'/rulesets/{id}' detail JSON" in e for e in validate_live_snapshot(summary_list))

    empty = tmp_path / "empty.json"
    empty.write_text("{}", encoding="utf-8")
    assert any("unrecognized snapshot payload" in e for e in validate_live_snapshot(empty))

    bad_bundle = tmp_path / "bad_bundle.json"
    bad_bundle.write_text(
        json.dumps(
            {
                "branch_ruleset": "not-an-object",
                "tag_rulesets": [],
                "unexpected_key": 123,
            }
        ),
        encoding="utf-8",
    )
    bundle_errs = validate_live_snapshot(bad_bundle)
    assert any("unknown snapshot bundle key" in e for e in bundle_errs)
    assert any("expected JSON object" in e for e in bundle_errs)
    assert any("expected non-empty list" in e for e in bundle_errs)
    assert main(["--live-json", str(bad_bundle)]) == 1
