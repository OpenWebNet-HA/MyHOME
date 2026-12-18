"""Run dependency-free frontend node:test suites as part of pytest.

The bus-monitor card (`bus_card.test.mjs`) and calibration hygiene guard
(`calibration-hygiene.test.mjs`, which also scans backend `cover_*.py` modules,
Python cover tests, and calibration docs) have no build step and no jsdom/npm
dependencies; their tests run on node's built-in test runner (node >= 20).
GitHub's ubuntu runners ship node, so CI always executes them on every PR;
locally the tests are skipped when node is missing unless CI is set, in which
case they fail loudly.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_TESTS = REPO_ROOT / "tests" / "frontend"


def _node() -> str | None:
    return shutil.which("node")


def _run_node_suite(test_file: Path) -> None:
    """Execute a dependency-free node:test file with TAP output and verify all tests pass."""
    node = _node()
    assert node is not None, "node is required in CI to run tests/frontend"

    # The TAP reporter is identical across node versions and regardless of TTY.
    result = subprocess.run(
        [node, "--test", "--test-reporter=tap", str(test_file)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    summary = "\n".join(line for line in result.stdout.splitlines() if line.startswith(("not ok", "# ")))
    assert result.returncode == 0, (
        f"node --test {test_file.name} failed (exit {result.returncode})\n"
        f"{summary}\n{result.stderr[-2000:]}"
    )
    counts = dict(re.findall(r"^# (tests|pass|fail) (\d+)$", result.stdout, re.M))
    assert counts.get("fail") == "0" and int(counts.get("pass", "0")) == int(counts.get("tests", "-1")) > 0, summary


@pytest.mark.skipif(
    _node() is None and not os.environ.get("CI"),
    reason="node is not installed; the card tests run in CI",
)
def test_bus_monitor_card_node_suite() -> None:
    """The card's workflow, export and transmit-guard tests must pass under node --test."""
    # Run the dependency-free upstream card suite here. The full panel suite
    # requires jsdom and runs after npm ci in the dedicated panel-tests workflow.
    _run_node_suite(FRONTEND_TESTS / "bus_card.test.mjs")


@pytest.mark.skipif(
    _node() is None and not os.environ.get("CI"),
    reason="node is not installed; the calibration hygiene tests run in CI",
)
def test_calibration_hygiene_node_suite() -> None:
    """Calibration hygiene checks (covering Python, docs, and panel files) must pass on every PR."""
    _run_node_suite(FRONTEND_TESTS / "calibration-hygiene.test.mjs")
