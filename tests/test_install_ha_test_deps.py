"""Tests for scripts/install_ha_test_deps.py and CI workflow constraint enforcement."""
from __future__ import annotations

import io
import re
import subprocess
import urllib.error
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import install_ha_test_deps as mod
from scripts.install_ha_test_deps import (
    CONSTRAINTS_MEMBER,
    DEFAULT_HARNESS_REQ,
    InstallError,
    extract_package_constraints,
    fetch_dev_package_constraints,
    find_wheel,
    install_dependencies,
    read_homeassistant_requirement,
    sanitize_git_ref,
    select_harness_requirement,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

CONSTRAINED_HA_WORKFLOWS = (
    "ownd-smoke.yml",
    "ha-upstream-compat.yml",
    "test-coverage.yaml",
    "pypi_standards.yml",
    "strict-typing.yml",
)

PYTEST_HA_WORKFLOWS = (
    "ownd-smoke.yml",
    "ha-upstream-compat.yml",
    "test-coverage.yaml",
    "pypi_standards.yml",
)


def _write_fake_wheel(
    wheel_dir: Path,
    *,
    dist_name: str,
    version: str,
    requires_dist: list[str] | None = None,
    extra_files: dict[str, bytes] | None = None,
    include_metadata: bool = True,
) -> Path:
    wheel_path = wheel_dir / f"{dist_name}-{version}-py3-none-any.whl"
    meta_lines = [
        "Metadata-Version: 2.1",
        f"Name: {dist_name}",
        f"Version: {version}",
    ]
    for req in requires_dist or ():
        meta_lines.append(f"Requires-Dist: {req}")
    metadata_bytes = ("\n".join(meta_lines) + "\n\n").encode("utf-8")

    with zipfile.ZipFile(wheel_path, "w") as archive:
        if include_metadata:
            archive.writestr(f"{dist_name}-{version}.dist-info/METADATA", metadata_bytes)
        for member, payload in (extra_files or {}).items():
            archive.writestr(member, payload)
    return wheel_path


# --- pyproject harness selection --------------------------------------------------------------


def test_select_harness_defaults_when_pyproject_missing_or_unlisted(tmp_path: Path) -> None:
    """Missing or unlisted pyproject.toml falls back to DEFAULT_HARNESS_REQ."""
    assert select_harness_requirement(tmp_path / "missing.toml") == DEFAULT_HARNESS_REQ

    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text("[project]\nname = 'x'\n", encoding="utf-8")
    assert select_harness_requirement(pyproject) == DEFAULT_HARNESS_REQ


def test_select_harness_reads_custom_component_pin_from_pyproject(tmp_path: Path) -> None:
    """select_harness_requirement reads pytest-homeassistant-custom-component from [project.optional-dependencies].test."""
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[project]\n"
        "name = 'custom-components-myhome'\n"
        "[project.optional-dependencies]\n"
        "test = [\n"
        "  'pytest>=8.0.0',\n"
        "  'pytest-homeassistant-custom-component>=0.13.100 ; python_version >= \"3.14\"',\n"
        "]\n",
        encoding="utf-8",
    )
    assert select_harness_requirement(pyproject) == "pytest-homeassistant-custom-component>=0.13.100"


def test_select_harness_prefers_official_pytest_homeassistant_when_migrated(
    tmp_path: Path,
) -> None:
    """Official pytest-homeassistant takes precedence over pytest-homeassistant-custom-component."""
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[project]\n"
        "name = 'custom-components-myhome'\n"
        "[project.optional-dependencies]\n"
        "test = [\n"
        "  'pytest-homeassistant-custom-component>=0.13.100',\n"
        "  'pytest-homeassistant==2026.12.3',\n"
        "]\n",
        encoding="utf-8",
    )
    assert select_harness_requirement(pyproject) == "pytest-homeassistant==2026.12.3"


def test_select_harness_rejects_malformed_pyproject(tmp_path: Path) -> None:
    """Malformed pyproject.toml raises InstallError."""
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text("[project\nbroken", encoding="utf-8")
    with pytest.raises(InstallError, match="Cannot parse"):
        select_harness_requirement(pyproject)


# --- wheel metadata, constraints extraction & git ref validation ------------------------------


def test_read_homeassistant_requirement_ignores_extra_conditional_entries(tmp_path: Path) -> None:
    """Unconditional homeassistant requirement is returned and extra-gated entries are ignored."""
    whl = _write_fake_wheel(
        tmp_path,
        dist_name="pytest_homeassistant_custom_component",
        version="0.13.375",
        requires_dist=[
            "pytest==9.0.3",
            'homeassistant>=2099.1.0 ; extra == "dev"',
            "homeassistant (==2026.10.4)",
        ],
    )
    assert read_homeassistant_requirement(whl) == "homeassistant ==2026.10.4"


def test_read_homeassistant_requirement_errors_when_missing_or_corrupt(tmp_path: Path) -> None:
    """Missing homeassistant requirement, missing METADATA, or corrupt wheel raises InstallError."""
    no_ha = _write_fake_wheel(
        tmp_path,
        dist_name="pytest_homeassistant_custom_component",
        version="0.13.375",
        requires_dist=["pytest==9.0.3"],
    )
    with pytest.raises(InstallError, match="no unconditional homeassistant requirement"):
        read_homeassistant_requirement(no_ha)

    no_meta = _write_fake_wheel(
        tmp_path,
        dist_name="pytest_homeassistant",
        version="0.0.1",
        include_metadata=False,
    )
    with pytest.raises(InstallError, match="no .dist-info/METADATA"):
        read_homeassistant_requirement(no_meta)

    corrupt = tmp_path / "corrupt-0.1-py3-none-any.whl"
    corrupt.write_bytes(b"not a zip")
    with pytest.raises(InstallError, match="Cannot read wheel"):
        read_homeassistant_requirement(corrupt)


def test_extract_package_constraints_validates_payload(tmp_path: Path) -> None:
    """extract_package_constraints writes non-empty constraints and rejects missing/empty files."""
    constraints_bytes = b"habluetooth==7.1.2\nbleak==3.0.2\n"
    ha_whl = _write_fake_wheel(
        tmp_path,
        dist_name="homeassistant",
        version="2026.10.4",
        extra_files={CONSTRAINTS_MEMBER: constraints_bytes},
    )
    dest = tmp_path / "nested" / "out_constraints.txt"
    assert extract_package_constraints(ha_whl, dest) == dest
    assert dest.read_bytes() == constraints_bytes

    missing_whl = _write_fake_wheel(tmp_path, dist_name="homeassistant", version="2026.10.3")
    with pytest.raises(InstallError, match="does not contain"):
        extract_package_constraints(missing_whl, dest)

    empty_whl = _write_fake_wheel(
        tmp_path,
        dist_name="homeassistant",
        version="2026.10.2",
        extra_files={CONSTRAINTS_MEMBER: b"   \n"},
    )
    with pytest.raises(InstallError, match="is empty"):
        extract_package_constraints(empty_whl, dest)


def test_find_wheel_raises_when_absent(tmp_path: Path) -> None:
    """find_wheel raises InstallError when no matching wheel exists."""
    with pytest.raises(InstallError, match="No wheel"):
        find_wheel(tmp_path, "homeassistant")


@pytest.mark.parametrize(
    "bad_ref",
    ["", "   ", "../evil", "dev; rm -rf /", "-flag", "ref with space"],
)
def test_sanitize_git_ref_rejects_unsafe_refs(bad_ref: str) -> None:
    """Unsafe or empty git refs are rejected with InstallError."""
    with pytest.raises(InstallError, match="Unsafe or empty git ref"):
        sanitize_git_ref(bad_ref)


def test_sanitize_git_ref_accepts_valid_refs() -> None:
    """Standard branch and tag names pass sanitize_git_ref unchanged."""
    assert sanitize_git_ref(" dev ") == "dev"
    assert sanitize_git_ref("release/2027.1") == "release/2027.1"


def test_fetch_dev_package_constraints_downloads_and_falls_back_to_git(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """fetch_dev_package_constraints uses raw URL first, falls back to git on HTTP/empty failure, and raises on dual failure."""
    seen_urls: list[str] = []
    git_calls: list[str] = []

    def fake_urlopen(req: Any, timeout: int = 30) -> io.BytesIO:
        seen_urls.append(req.full_url)
        return io.BytesIO(b"habluetooth==10.0.1\nbluetooth-auto-recovery==1.7.2\n")

    def fake_git_fetch(ref: str) -> bytes:
        git_calls.append(ref)
        return b"habluetooth==10.0.1\n# from git fallback\n"

    # 1. Raw URL succeeds -> git fallback is not invoked
    dest = tmp_path / "dev_constraints.txt"
    result = fetch_dev_package_constraints(
        "dev", dest, urlopen=fake_urlopen, git_fetch=fake_git_fetch
    )
    assert result == dest
    assert seen_urls == [
        "https://raw.githubusercontent.com/home-assistant/core/dev/homeassistant/package_constraints.txt"
    ]
    assert git_calls == []
    assert dest.read_text(encoding="utf-8").startswith("habluetooth==10.0.1")

    # 2. Raw URL hits HTTP 429 -> falls back cleanly to shallow blobless git fetch
    def rate_limited_urlopen(req: Any, timeout: int = 30) -> io.BytesIO:
        raise urllib.error.HTTPError(
            req.full_url, 429, "Too Many Requests", hdrs=None, fp=None  # type: ignore[arg-type]
        )

    dest_fallback = tmp_path / "dev_constraints_fallback.txt"
    result_fallback = fetch_dev_package_constraints(
        "dev", dest_fallback, urlopen=rate_limited_urlopen, git_fetch=fake_git_fetch
    )
    assert result_fallback == dest_fallback
    assert git_calls == ["dev"]
    assert "# from git fallback" in dest_fallback.read_text(encoding="utf-8")
    assert "::notice title=Home Assistant constrained deps::" in capsys.readouterr().out

    # 3. Raw URL returns empty payload -> falls back to git fetch
    def empty_urlopen(req: Any, timeout: int = 30) -> io.BytesIO:
        return io.BytesIO(b"   \n")

    dest_empty = tmp_path / "dev_constraints_empty_fallback.txt"
    fetch_dev_package_constraints(
        "dev", dest_empty, urlopen=empty_urlopen, git_fetch=fake_git_fetch
    )
    assert git_calls == ["dev", "dev"]
    assert "# from git fallback" in dest_empty.read_text(encoding="utf-8")

    # 4. Both raw URL and git fallback fail -> raises InstallError with both diagnostics
    def failing_urlopen(req: Any, timeout: int = 30) -> io.BytesIO:
        raise urllib.error.URLError("network down")

    def failing_git_fetch(ref: str) -> bytes:
        raise InstallError("Git fallback clone failed (exit 128)")

    with pytest.raises(InstallError, match="Failed to fetch.*Git fallback clone failed"):
        fetch_dev_package_constraints(
            "dev", dest, urlopen=failing_urlopen, git_fetch=failing_git_fetch
        )

    with pytest.raises(InstallError, match="is empty.*git fallback returned empty"):
        fetch_dev_package_constraints(
            "dev", dest, urlopen=empty_urlopen, git_fetch=lambda _ref: b"  \n"
        )


def test_fetch_dev_constraints_via_git_invokes_blobless_clone_and_show() -> None:
    """_fetch_dev_constraints_via_git runs shallow blobless clone + git show and checks errors."""
    seen_cmds: list[list[str]] = []

    def ok_run(
        cmd: list[str], *, capture_output: bool, check: bool
    ) -> subprocess.CompletedProcess[bytes]:
        seen_cmds.append(cmd)
        if cmd[1] == "clone":
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
        return subprocess.CompletedProcess(
            cmd, 0, stdout=b"habluetooth==10.0.1\n", stderr=b""
        )

    payload = mod._fetch_dev_constraints_via_git("dev", run_cmd=ok_run)
    assert payload == b"habluetooth==10.0.1\n"
    assert len(seen_cmds) == 2
    assert seen_cmds[0][:9] == [
        "git",
        "clone",
        "--quiet",
        "--depth",
        "1",
        "--filter=blob:none",
        "--no-checkout",
        "--branch",
        "dev",
    ]
    assert seen_cmds[0][9] == mod.DEV_REPO_URL
    assert seen_cmds[1][:2] == ["git", "-C"]
    assert seen_cmds[1][3:] == ["show", f"HEAD:{CONSTRAINTS_MEMBER}"]

    def fail_clone(
        cmd: list[str], *, capture_output: bool, check: bool
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(cmd, 128, stdout=b"", stderr=b"auth error")

    with pytest.raises(InstallError, match="Git fallback clone.*exit 128"):
        mod._fetch_dev_constraints_via_git("dev", run_cmd=fail_clone)

    def fail_show(
        cmd: list[str], *, capture_output: bool, check: bool
    ) -> subprocess.CompletedProcess[bytes]:
        if cmd[1] == "clone":
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
        return subprocess.CompletedProcess(cmd, 128, stdout=b"", stderr=b"not found")

    with pytest.raises(InstallError, match="Git fallback git show.*exit 128"):
        mod._fetch_dev_constraints_via_git("dev", run_cmd=fail_show)

    def empty_show(
        cmd: list[str], *, capture_output: bool, check: bool
    ) -> subprocess.CompletedProcess[bytes]:
        if cmd[1] == "clone":
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"  \n", stderr=b"")

    with pytest.raises(InstallError, match="is empty"):
        mod._fetch_dev_constraints_via_git("dev", run_cmd=empty_show)

    def missing_git(
        cmd: list[str], *, capture_output: bool, check: bool
    ) -> subprocess.CompletedProcess[bytes]:
        raise OSError("git binary not found")

    with pytest.raises(InstallError, match="Git fallback failed while cloning"):
        mod._fetch_dev_constraints_via_git("dev", run_cmd=missing_git)


def test_default_runner_strips_pip_constraint_only_for_pip_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient PIP_CONSTRAINT is stripped on pip download but preserved on pip install."""
    seen_envs: list[dict[str, str] | None] = []

    class _Proc:
        returncode = 0

    def fake_run(cmd: list[str], *, check: bool, env: dict[str, str] | None) -> _Proc:
        seen_envs.append(env)
        return _Proc()

    monkeypatch.setenv("PIP_CONSTRAINT", "/tmp/stale-constraints.txt")
    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    assert mod.default_runner(["python", "-m", "pip", "download", "homeassistant"]) == 0
    assert seen_envs[0] is not None
    assert "PIP_CONSTRAINT" not in seen_envs[0]

    assert mod.default_runner(["python", "-m", "pip", "install", "-c", "c.txt", "mypy"]) == 0
    assert seen_envs[1] is None


# --- full installation orchestration (stable / beta / dev) ------------------------------------


def test_install_dependencies_stable_applies_ha_constraints_in_single_pass(
    tmp_path: Path,
) -> None:
    """Stable channel downloads harness + HA wheels, extracts constraints, installs in one pass."""
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[project]\n"
        "name = 'custom-components-myhome'\n"
        "[project.optional-dependencies]\n"
        "test = ['pytest-homeassistant-custom-component>=0.13.100']\n",
        encoding="utf-8",
    )
    persisted_constraints = tmp_path / "out" / "ha_constraints.txt"

    calls: list[list[str]] = []
    observed_constraints: list[str] = []

    def fake_runner(cmd: list[str]) -> int:
        calls.append(cmd)
        if cmd[1:4] == ["-m", "pip", "download"]:
            dest = Path(cmd[cmd.index("--dest") + 1])
            spec = cmd[-1]
            if spec.startswith("pytest-homeassistant-custom-component"):
                _write_fake_wheel(
                    dest,
                    dist_name="pytest_homeassistant_custom_component",
                    version="0.13.375",
                    requires_dist=["homeassistant==2026.10.4"],
                )
            elif spec == "homeassistant==2026.10.4":
                _write_fake_wheel(
                    dest,
                    dist_name="homeassistant",
                    version="2026.10.4",
                    extra_files={CONSTRAINTS_MEMBER: b"habluetooth==7.1.2\n"},
                )
            return 0
        if "-c" in cmd:
            c_file = Path(cmd[cmd.index("-c") + 1])
            observed_constraints.append(c_file.read_text(encoding="utf-8"))
        return 0

    out = install_dependencies(
        channel="stable",
        extra_deps=("mypy", "pytest-cov"),
        pyproject_path=pyproject,
        constraints_out=persisted_constraints,
        python="python3.14",
        work_dir=tmp_path,
        run=fake_runner,
    )

    assert out == persisted_constraints
    assert persisted_constraints.read_text(encoding="utf-8") == "habluetooth==7.1.2\n"
    assert len(calls) == 3
    assert calls[0][:6] == [
        "python3.14",
        "-m",
        "pip",
        "download",
        "--no-deps",
        "--only-binary=:all:",
    ]
    assert calls[0][-1] == "pytest-homeassistant-custom-component>=0.13.100"
    assert calls[1][-1] == "homeassistant==2026.10.4"
    assert calls[2][:6] == [
        "python3.14",
        "-m",
        "pip",
        "install",
        "-c",
        str(persisted_constraints),
    ]
    assert any("pytest_homeassistant_custom_component-0.13.375" in a for a in calls[2])
    assert any("homeassistant-2026.10.4" in a for a in calls[2])
    assert calls[2][-2:] == ["mypy", "pytest-cov"]
    assert observed_constraints == ["habluetooth==7.1.2\n"]


def test_install_dependencies_stable_no_harness_with_ha_spec_skips_harness_download(
    tmp_path: Path,
) -> None:
    """Stable + --no-harness + --ha-spec skips downloading the harness wheel and reading pyproject."""
    malformed_pyproject = tmp_path / "broken_pyproject.toml"
    malformed_pyproject.write_text("[project\nbroken", encoding="utf-8")
    persisted_constraints = tmp_path / "out" / "ha_constraints.txt"

    calls: list[list[str]] = []
    observed_constraints: list[str] = []

    def fake_runner(cmd: list[str]) -> int:
        calls.append(cmd)
        if cmd[1:4] == ["-m", "pip", "download"]:
            dest = Path(cmd[cmd.index("--dest") + 1])
            spec = cmd[-1]
            assert spec == "homeassistant==2026.10.4"
            _write_fake_wheel(
                dest,
                dist_name="homeassistant",
                version="2026.10.4",
                extra_files={CONSTRAINTS_MEMBER: b"habluetooth==7.1.2\n"},
            )
            return 0
        if "-c" in cmd:
            observed_constraints.append(
                Path(cmd[cmd.index("-c") + 1]).read_text(encoding="utf-8")
            )
        return 0

    out = install_dependencies(
        channel="stable",
        extra_deps=("mypy",),
        pyproject_path=malformed_pyproject,
        ha_spec="  homeassistant==2026.10.4  ",
        no_harness=True,
        constraints_out=persisted_constraints,
        python="python3.14",
        work_dir=tmp_path,
        run=fake_runner,
    )

    assert out == persisted_constraints
    assert len(calls) == 2
    assert calls[0][:6] == [
        "python3.14",
        "-m",
        "pip",
        "download",
        "--no-deps",
        "--only-binary=:all:",
    ]
    assert calls[0][-1] == "homeassistant==2026.10.4"
    assert calls[1][:6] == [
        "python3.14",
        "-m",
        "pip",
        "install",
        "-c",
        str(persisted_constraints),
    ]
    assert not any("pytest_homeassistant" in a for a in calls[1])
    assert any("homeassistant-2026.10.4" in a for a in calls[1])
    assert calls[1][-1] == "mypy"
    assert observed_constraints == ["habluetooth==7.1.2\n"]

    with pytest.raises(InstallError, match="Failed to download Home Assistant wheel"):
        install_dependencies(
            channel="stable",
            ha_spec="homeassistant==2026.10.4",
            no_harness=True,
            work_dir=tmp_path,
            run=lambda _cmd: 2,
        )


@pytest.mark.parametrize("ha_spec", [None, "", "   "])
def test_install_dependencies_stable_no_harness_without_ha_spec_reads_harness_metadata(
    tmp_path: Path, ha_spec: str | None
) -> None:
    """Stable + --no-harness without an explicit --ha-spec still downloads the harness for metadata only."""
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> int:
        calls.append(cmd)
        if cmd[1:4] == ["-m", "pip", "download"]:
            dest = Path(cmd[cmd.index("--dest") + 1])
            spec = cmd[-1]
            if spec.startswith("pytest-homeassistant-custom-component"):
                _write_fake_wheel(
                    dest,
                    dist_name="pytest_homeassistant_custom_component",
                    version="0.13.375",
                    requires_dist=["homeassistant==2026.10.4"],
                )
            elif spec == "homeassistant==2026.10.4":
                _write_fake_wheel(
                    dest,
                    dist_name="homeassistant",
                    version="2026.10.4",
                    extra_files={CONSTRAINTS_MEMBER: b"habluetooth==7.1.2\n"},
                )
        return 0

    install_dependencies(
        channel="stable",
        extra_deps=("mypy",),
        harness_req="pytest-homeassistant-custom-component>=0.13.100",
        ha_spec=ha_spec,
        no_harness=True,
        python="python3.14",
        work_dir=tmp_path,
        run=fake_runner,
    )

    assert len(calls) == 3
    assert calls[0][-1] == "pytest-homeassistant-custom-component>=0.13.100"
    assert calls[1][-1] == "homeassistant==2026.10.4"
    assert calls[2][:5] == ["python3.14", "-m", "pip", "install", "-c"]
    assert not any("pytest_homeassistant_custom_component" in a for a in calls[2])
    assert any("homeassistant-2026.10.4" in a for a in calls[2])
    assert calls[2][-1] == "mypy"


def test_install_dependencies_stable_with_harness_and_ha_spec_installs_both_wheels(
    tmp_path: Path,
) -> None:
    """Stable + --ha-spec (without --no-harness) still downloads and installs the harness wheel."""
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> int:
        calls.append(cmd)
        if cmd[1:4] == ["-m", "pip", "download"]:
            dest = Path(cmd[cmd.index("--dest") + 1])
            spec = cmd[-1]
            if spec.startswith("pytest-homeassistant-custom-component"):
                _write_fake_wheel(
                    dest,
                    dist_name="pytest_homeassistant_custom_component",
                    version="0.13.375",
                    requires_dist=["pytest==9.0.3"],
                )
            elif spec == "homeassistant==2026.10.4":
                _write_fake_wheel(
                    dest,
                    dist_name="homeassistant",
                    version="2026.10.4",
                    extra_files={CONSTRAINTS_MEMBER: b"habluetooth==7.1.2\n"},
                )
        return 0

    install_dependencies(
        channel="stable",
        extra_deps=("mypy",),
        harness_req="pytest-homeassistant-custom-component>=0.13.100",
        ha_spec="homeassistant==2026.10.4",
        no_harness=False,
        python="python3.14",
        work_dir=tmp_path,
        run=fake_runner,
    )

    assert len(calls) == 3
    assert calls[0][-1] == "pytest-homeassistant-custom-component>=0.13.100"
    assert calls[1][-1] == "homeassistant==2026.10.4"
    assert any("pytest_homeassistant_custom_component-0.13.375" in a for a in calls[2])
    assert any("homeassistant-2026.10.4" in a for a in calls[2])
    assert calls[2][-1] == "mypy"


def test_install_dependencies_beta_downloads_pre_wheel_and_installs_harness_no_deps(
    tmp_path: Path,
) -> None:
    """Beta channel downloads --pre HA wheel, constrains install, then installs harness --no-deps."""
    calls: list[list[str]] = []
    observed_constraints: list[str] = []

    def fake_runner(cmd: list[str]) -> int:
        calls.append(cmd)
        if cmd[1:4] == ["-m", "pip", "download"]:
            dest = Path(cmd[cmd.index("--dest") + 1])
            _write_fake_wheel(
                dest,
                dist_name="homeassistant",
                version="2026.12.0b2",
                extra_files={CONSTRAINTS_MEMBER: b"habluetooth==9.0.0\n"},
            )
            return 0
        if "-c" in cmd:
            observed_constraints.append(Path(cmd[cmd.index("-c") + 1]).read_text(encoding="utf-8"))
        return 0

    install_dependencies(
        channel="beta",
        extra_deps=("pytest", "pytest-freezer"),
        harness_req="pytest-homeassistant-custom-component>=0.13.100",
        python="python3.14",
        work_dir=tmp_path,
        run=fake_runner,
    )

    assert len(calls) == 3
    assert "--pre" in calls[0]
    assert calls[0][-1] == "homeassistant"
    assert calls[1][:5] == ["python3.14", "-m", "pip", "install", "-c"]
    assert any("homeassistant-2026.12.0b2" in a for a in calls[1])
    assert calls[1][-2:] == ["pytest", "pytest-freezer"]
    assert calls[2] == [
        "python3.14",
        "-m",
        "pip",
        "install",
        "--no-deps",
        "pytest-homeassistant-custom-component>=0.13.100",
    ]
    assert observed_constraints == ["habluetooth==9.0.0\n"]


def test_install_dependencies_dev_fetches_constraints_before_git_install(tmp_path: Path) -> None:
    """Dev channel fetches package_constraints.txt from core@dev before installing HA from git."""
    calls: list[list[str]] = []
    observed_constraints: list[str] = []
    fetched_refs: list[str] = []

    def fake_fetcher(ref: str, dest: Path) -> Path:
        fetched_refs.append(ref)
        dest.write_text("habluetooth==10.0.1\n", encoding="utf-8")
        return dest

    def fake_runner(cmd: list[str]) -> int:
        calls.append(cmd)
        if "-c" in cmd:
            observed_constraints.append(Path(cmd[cmd.index("-c") + 1]).read_text(encoding="utf-8"))
        return 0

    install_dependencies(
        channel="dev",
        extra_deps=("pytest", "pytest-freezer"),
        harness_req="pytest-homeassistant-custom-component",
        python="python3.14",
        work_dir=tmp_path,
        run=fake_runner,
        fetch_dev_constraints=fake_fetcher,
    )

    assert fetched_refs == ["dev"]
    assert len(calls) == 2
    assert calls[0][:5] == ["python3.14", "-m", "pip", "install", "-c"]
    assert calls[0][6:] == [
        "git+https://github.com/home-assistant/core.git@dev",
        "pytest",
        "pytest-freezer",
    ]
    assert calls[1] == [
        "python3.14",
        "-m",
        "pip",
        "install",
        "--no-deps",
        "pytest-homeassistant-custom-component",
    ]
    assert observed_constraints == ["habluetooth==10.0.1\n"]


def test_install_dependencies_no_harness_and_error_handling(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--no-harness skips installing the harness and errors surface cleanly via InstallError/main."""
    calls: list[list[str]] = []

    def fake_fetcher(ref: str, dest: Path) -> Path:
        dest.write_text("habluetooth==10.0.1\n", encoding="utf-8")
        return dest

    def ok_runner(cmd: list[str]) -> int:
        calls.append(cmd)
        return 0

    install_dependencies(
        channel="dev",
        extra_deps=("mypy",),
        no_harness=True,
        work_dir=tmp_path,
        run=ok_runner,
        fetch_dev_constraints=fake_fetcher,
    )
    assert len(calls) == 1

    with pytest.raises(InstallError, match="Unsupported channel"):
        install_dependencies(channel="nightly", run=ok_runner)

    def fail_runner(cmd: list[str]) -> int:
        return 2

    with pytest.raises(InstallError, match="Failed to download harness wheel"):
        install_dependencies(channel="stable", work_dir=tmp_path, run=fail_runner)

    with pytest.raises(InstallError, match="Failed to download Home Assistant beta wheel"):
        install_dependencies(channel="beta", work_dir=tmp_path, run=fail_runner)

    with pytest.raises(InstallError, match="Failed to install constrained dev"):
        install_dependencies(
            channel="dev",
            work_dir=tmp_path,
            run=fail_runner,
            fetch_dev_constraints=fake_fetcher,
        )

    rc = mod.main(["--channel", "dev", "--dev-ref", "../bad"])
    assert rc == 1
    assert "::error title=Home Assistant constrained deps::" in capsys.readouterr().out


# --- CI workflow regression contracts ---------------------------------------------------------


def test_all_workflow_files_are_valid_yaml_and_never_run_unconstrained_ha_bootstrap() -> None:
    """No CI workflow runs unconstrained pip install of PHCC, --pre homeassistant, or HA core@dev."""
    workflow_files = sorted(
        [*WORKFLOWS_DIR.glob("*.yml"), *WORKFLOWS_DIR.glob("*.yaml")]
    )
    assert workflow_files

    unconstrained_patterns = (
        re.compile(r"(?m)^\s*(?:python\s+-m\s+)?pip\s+install\s+pytest-homeassistant-custom-component(?:\s|$)(?!.*--no-deps)"),
        re.compile(r"(?m)^\s*(?:python\s+-m\s+)?pip\s+install\s+--pre\s+homeassistant(?:\s|$)"),
        re.compile(r"(?m)^\s*(?:python\s+-m\s+)?pip\s+install\s+.*home-assistant/core\.git@dev"),
    )

    for wf_path in workflow_files:
        parsed = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict), f"{wf_path.name} did not parse as a YAML mapping"
        jobs = parsed.get("jobs", {})
        assert isinstance(jobs, dict)
        for job_id, job in jobs.items():
            for step in job.get("steps", ()):
                run_script = step.get("run")
                if not isinstance(run_script, str):
                    continue
                for pattern in unconstrained_patterns:
                    assert pattern.search(run_script) is None, (
                        f"{wf_path.name} ({job_id} / {step.get('name')!r}) runs an "
                        f"unconstrained Home Assistant bootstrap matching {pattern.pattern}"
                    )


@pytest.mark.parametrize("workflow_name", CONSTRAINED_HA_WORKFLOWS)
def test_ha_workflows_use_constrained_installer_script(workflow_name: str) -> None:
    """All 5 HA CI workflows invoke scripts/install_ha_test_deps.py and log habluetooth."""
    wf_path = WORKFLOWS_DIR / workflow_name
    text = wf_path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(text)
    assert isinstance(parsed, dict)
    assert "python scripts/install_ha_test_deps.py" in text
    assert "habluetooth" in text


@pytest.mark.parametrize("workflow_name", PYTEST_HA_WORKFLOWS)
def test_ha_pytest_workflows_invoke_seed_core_translations(workflow_name: str) -> None:
    """All workflows running Home Assistant pytest invoke scripts/seed_core_translations.py."""
    wf_path = WORKFLOWS_DIR / workflow_name
    text = wf_path.read_text(encoding="utf-8")
    assert "python scripts/seed_core_translations.py" in text
