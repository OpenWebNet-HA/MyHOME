"""Tests for compulsory non-author Owner governance invariants (`verify_repo_governance.py`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from scripts.verify_repo_governance import (
    REPO_ROOT,
    main,
    parse_codeowners,
    validate_branch_ruleset,
    validate_codeowners_file,
    validate_myhome_repo,
    validate_ownd_repo,
    validate_pypi_environment,
    validate_tag_ruleset,
)


def _valid_branch_ruleset() -> dict[str, Any]:
    return {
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
                            "reviewer": {"type": "Team"},
                        }
                    ],
                },
            },
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": False,
                    "do_not_enforce_on_create": True,
                    "required_status_checks": [{"context": "validate", "integration_id": 15368}],
                },
            },
        ],
    }


def test_myhome_repo_governance_passes_on_live_checkout() -> None:
    """Verify the checked-in MyHOME CODEOWNERS, manifest.json, and docs.yml pass."""
    assert validate_myhome_repo(REPO_ROOT) == []
    assert main([]) == 0


def test_codeowners_and_repo_validators_catch_drift(tmp_path: Path) -> None:
    """Verify missing CODEOWNERS, missing @gdluck codeowner, and missing ancestry checks fail."""
    assert validate_codeowners_file(tmp_path / "CODEOWNERS") != []

    bad_co = tmp_path / ".github" / "CODEOWNERS"
    bad_co.parent.mkdir(parents=True)
    bad_co.write_text("# comment only\n* @someone-else\n", encoding="utf-8")
    assert parse_codeowners(bad_co.read_text(encoding="utf-8")) == {"*": ("@someone-else",)}
    errs = validate_codeowners_file(bad_co)
    assert len(errs) == 2

    # Build a drifted MyHOME tree and verify all three checks fire
    manifest_dir = tmp_path / "custom_components" / "myhome"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "manifest.json").write_text(
        json.dumps({"codeowners": ["@anotherjulien", "@GreenGrassBlueOcean"]}),
        encoding="utf-8",
    )
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "docs.yml").write_text("name: docs\n", encoding="utf-8")
    repo_errs = validate_myhome_repo(tmp_path)
    assert any("@gdluck" in err for err in repo_errs)
    assert any("ancestry" in err for err in repo_errs)

    # Fix synthetic MyHOME + synthetic OWNd tree and verify CLI exit codes
    bad_co.write_text("* @OpenWebNet-HA/owners\n/.github/ @OpenWebNet-HA/owners\n", encoding="utf-8")
    (manifest_dir / "manifest.json").write_text(
        json.dumps({"codeowners": ["@anotherjulien", "@gdluck", "@GreenGrassBlueOcean"]}),
        encoding="utf-8",
    )
    (wf_dir / "docs.yml").write_text(
        "git merge-base --is-ancestor HEAD refs/remotes/origin/master\n",
        encoding="utf-8",
    )
    assert validate_myhome_repo(tmp_path) == []

    ownd_dir = tmp_path / "OWNd"
    (ownd_dir / ".github" / "workflows").mkdir(parents=True)
    assert main(["--ownd-dir", str(ownd_dir)]) == 1
    (ownd_dir / ".github" / "CODEOWNERS").write_text(
        "* @OpenWebNet-HA/owners\n/.github/ @OpenWebNet-HA/owners\n",
        encoding="utf-8",
    )
    (ownd_dir / ".github" / "workflows" / "release.yml").write_text(
        "git merge-base --is-ancestor HEAD refs/remotes/origin/master\n",
        encoding="utf-8",
    )
    assert validate_ownd_repo(ownd_dir) == []
    assert main(["--ownd-dir", str(ownd_dir)]) == 0


def test_ruleset_and_environment_validators_enforce_four_eyes_invariants() -> None:
    """Verify branch ruleset, tag ruleset, and PyPI environment validators reject weakened configs."""
    valid_branch = _valid_branch_ruleset()
    assert validate_branch_ruleset(valid_branch) == []

    weak_branch = _valid_branch_ruleset()
    weak_branch["bypass_actors"] = [{"actor_type": "OrganizationAdmin"}]
    weak_branch["conditions"]["ref_name"]["include"] = ["~DEFAULT_BRANCH"]
    weak_branch["rules"][2]["parameters"]["require_last_push_approval"] = False
    weak_branch["rules"][2]["parameters"]["required_reviewers"] = []
    weak_branch["rules"][3]["parameters"]["required_status_checks"] = []
    branch_errs = validate_branch_ruleset(weak_branch)
    assert any("bypass_actors" in err for err in branch_errs)
    assert any("chore/release-*" in err for err in branch_errs)
    assert any("require_last_push_approval" in err for err in branch_errs)
    assert any("required_reviewers" in err for err in branch_errs)
    assert any("required_status_checks" in err for err in branch_errs)

    valid_tag = {
        "target": "tag",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": ["~ALL"]}},
        "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}],
    }
    assert validate_tag_ruleset(valid_tag) == []
    assert validate_tag_ruleset({"target": "branch", "enforcement": "disabled", "bypass_actors": [1]}) != []

    valid_pypi = {
        "can_admins_bypass": False,
        "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
        "protection_rules": [
            {
                "type": "required_reviewers",
                "prevent_self_review": True,
                "reviewers": [{"type": "Team"}],
            }
        ],
    }
    assert validate_pypi_environment(valid_pypi) == []
    assert validate_pypi_environment({"can_admins_bypass": True, "protection_rules": []}) != []
