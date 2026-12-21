#!/usr/bin/env python3
"""Install Home Assistant and test dependencies under HA's package_constraints.txt.

Home Assistant wheels declare direct dependencies such as ``home-assistant-bluetooth==2.0.0``,
whose own wheel metadata leaves transitive Bluetooth packages upper-unbounded
(``habluetooth>=4.0``) and relies on ``homeassistant/package_constraints.txt`` inside the
``homeassistant`` distribution to pin them (for example ``habluetooth==7.1.2`` on HA 2026.10.4).

Installing ``pytest-homeassistant-custom-component``, ``--pre homeassistant``, or
``home-assistant/core@dev`` without ``-c package_constraints.txt`` lets ``pip`` pull
unconstrained breaking transitive releases from PyPI (such as ``habluetooth>=10``, which
removed ``habluetooth.util.recover_adapter`` while ``pytest-homeassistant-custom-component``'s
session-wide ``mock_bluetooth_adapters`` fixture still patches it).

This script resolves that chicken-and-egg bootstrap in a single constrained ``pip install`` pass:
- ``stable``: downloads the harness wheel (``--no-deps``), reads its unconditional
  ``homeassistant`` requirement from ``.dist-info/METADATA``, downloads that ``homeassistant``
  wheel (``--no-deps``), extracts ``homeassistant/package_constraints.txt``, and installs the
  harness wheel + ``homeassistant`` wheel + extra dependencies in a single
  ``pip install -c package_constraints.txt`` call (skipping the harness download when both
  ``--no-harness`` and ``--ha-spec`` are given).
- ``beta``: downloads the latest prerelease ``homeassistant`` wheel (``--no-deps --pre``),
  extracts ``homeassistant/package_constraints.txt``, installs ``homeassistant`` + extra
  dependencies under ``-c package_constraints.txt``, and installs the harness with ``--no-deps``.
- ``dev``: fetches ``homeassistant/package_constraints.txt`` from ``home-assistant/core@dev``
  first, installs ``git+https://github.com/home-assistant/core.git@dev`` + extra dependencies
  under ``-c package_constraints.txt``, and installs the harness with ``--no-deps``.
"""
from __future__ import annotations

import argparse
import email
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PYPROJECT = REPO_ROOT / "pyproject.toml"
DEFAULT_HARNESS_REQ = "pytest-homeassistant-custom-component"
HARNESS_PACKAGES = ("pytest-homeassistant", "pytest-homeassistant-custom-component")
CONSTRAINTS_MEMBER = "homeassistant/package_constraints.txt"
DEV_REPO_URL = "https://github.com/home-assistant/core.git"
DEV_CONSTRAINTS_URL_PREFIX = "https://raw.githubusercontent.com/home-assistant/core/"
DEFAULT_DEV_REF = "dev"
VALID_CHANNELS = ("stable", "beta", "dev")

_REQ_NAME_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
_EXTRA_MARKER_RE = re.compile(r"\bextra\s*==")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")

Runner = Callable[[list[str]], int]
ConstraintsFetcher = Callable[[str, Path], Path]


class InstallError(Exception):
    """Dependency resolution or installation failed."""


def canonicalize_name(name: str) -> str:
    """Return the PEP 503 canonical package name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def requirement_name(requirement: str) -> str | None:
    """Extract the canonical package name from a PEP 508 requirement string."""
    head = requirement.split(";", 1)[0].strip()
    match = _REQ_NAME_RE.match(head)
    if match is None:
        return None
    return canonicalize_name(match.group(1))


def sanitize_git_ref(raw_ref: str) -> str:
    """Validate and return a safe git ref name, raising InstallError otherwise."""
    candidate = raw_ref.strip()
    if not candidate or ".." in candidate or not _SAFE_REF_RE.fullmatch(candidate):
        raise InstallError(f"Unsafe or empty git ref: {raw_ref!r}")
    return candidate


def select_harness_requirement(pyproject_path: Path = DEFAULT_PYPROJECT) -> str:
    """Select the Home Assistant pytest harness requirement from pyproject.toml."""
    if not pyproject_path.is_file():
        return DEFAULT_HARNESS_REQ
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as err:
        raise InstallError(f"Cannot parse {pyproject_path}: {err}") from err

    project = data.get("project")
    if not isinstance(project, dict):
        return DEFAULT_HARNESS_REQ

    candidates: list[str] = []
    deps = project.get("dependencies")
    if isinstance(deps, list):
        candidates.extend(d for d in deps if isinstance(d, str))
    optional = project.get("optional-dependencies")
    if isinstance(optional, dict):
        test_deps = optional.get("test")
        if isinstance(test_deps, list):
            candidates.extend(d for d in test_deps if isinstance(d, str))

    for target in HARNESS_PACKAGES:
        for req in candidates:
            if requirement_name(req) == target:
                return req.split(";", 1)[0].strip()
    return DEFAULT_HARNESS_REQ


def find_wheel(wheel_dir: Path, package_name: str) -> Path:
    """Find the downloaded wheel for ``package_name`` in ``wheel_dir``."""
    target = canonicalize_name(package_name)
    matches = sorted(
        whl
        for whl in wheel_dir.glob("*.whl")
        if canonicalize_name(whl.name.split("-", 1)[0]) == target
    )
    if not matches:
        raise InstallError(f"No wheel for {package_name!r} found in {wheel_dir}")
    return matches[-1]


def read_homeassistant_requirement(harness_wheel: Path) -> str:
    """Read the unconditional ``homeassistant`` requirement from a harness wheel."""
    try:
        with zipfile.ZipFile(harness_wheel) as archive:
            metadata_names = [
                name
                for name in archive.namelist()
                if name.count("/") == 1 and name.endswith(".dist-info/METADATA")
            ]
            if not metadata_names:
                raise InstallError(f"{harness_wheel.name} has no .dist-info/METADATA")
            raw_meta = archive.read(metadata_names[0])
    except (OSError, zipfile.BadZipFile) as err:
        raise InstallError(f"Cannot read wheel {harness_wheel}: {err}") from err

    message = email.message_from_bytes(raw_meta)
    for raw_req in message.get_all("Requires-Dist") or ():
        spec_part, sep, marker_part = raw_req.partition(";")
        if sep and _EXTRA_MARKER_RE.search(marker_part):
            continue
        cleaned = spec_part.strip().replace("(", "").replace(")", "")
        if requirement_name(cleaned) == "homeassistant":
            return cleaned
    raise InstallError(
        f"{harness_wheel.name} declares no unconditional homeassistant requirement"
    )


def extract_package_constraints(ha_wheel: Path, destination: Path) -> Path:
    """Extract ``homeassistant/package_constraints.txt`` from ``ha_wheel``."""
    try:
        with zipfile.ZipFile(ha_wheel) as archive:
            if CONSTRAINTS_MEMBER not in archive.namelist():
                raise InstallError(
                    f"{ha_wheel.name} does not contain {CONSTRAINTS_MEMBER}"
                )
            payload = archive.read(CONSTRAINTS_MEMBER)
    except (OSError, zipfile.BadZipFile) as err:
        raise InstallError(f"Cannot read wheel {ha_wheel}: {err}") from err

    if not payload.strip():
        raise InstallError(f"{CONSTRAINTS_MEMBER} in {ha_wheel.name} is empty")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(payload)
    return destination


def _fetch_dev_constraints_via_git(
    safe_ref: str,
    *,
    run_cmd: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
) -> bytes:
    """Fetch ``homeassistant/package_constraints.txt`` via a shallow blobless git clone."""
    with tempfile.TemporaryDirectory(prefix="myhome-ha-dev-git-") as tmp_dir:
        repo_dir = Path(tmp_dir) / "core"
        try:
            clone_res = run_cmd(
                [
                    "git",
                    "clone",
                    "--quiet",
                    "--depth",
                    "1",
                    "--filter=blob:none",
                    "--no-checkout",
                    "--branch",
                    safe_ref,
                    DEV_REPO_URL,
                    str(repo_dir),
                ],
                capture_output=True,
                check=False,
            )
        except OSError as err:
            raise InstallError(
                f"Git fallback failed while cloning {DEV_REPO_URL}@{safe_ref}: {err}"
            ) from err
        if clone_res.returncode != 0:
            stderr = (clone_res.stderr or b"").decode("utf-8", errors="replace").strip()
            raise InstallError(
                f"Git fallback clone of {DEV_REPO_URL}@{safe_ref} failed "
                f"(exit {clone_res.returncode}): {stderr}"
            )

        try:
            show_res = run_cmd(
                [
                    "git",
                    "-C",
                    str(repo_dir),
                    "show",
                    f"HEAD:{CONSTRAINTS_MEMBER}",
                ],
                capture_output=True,
                check=False,
            )
        except OSError as err:
            raise InstallError(
                f"Git fallback failed while reading HEAD:{CONSTRAINTS_MEMBER}: {err}"
            ) from err
        if show_res.returncode != 0:
            stderr = (show_res.stderr or b"").decode("utf-8", errors="replace").strip()
            raise InstallError(
                f"Git fallback git show HEAD:{CONSTRAINTS_MEMBER} failed "
                f"(exit {show_res.returncode}): {stderr}"
            )
        payload = show_res.stdout or b""
        if not payload.strip():
            raise InstallError(
                f"Git fallback {CONSTRAINTS_MEMBER} from {DEV_REPO_URL}@{safe_ref} is empty"
            )
        return payload


def fetch_dev_package_constraints(
    dev_ref: str,
    destination: Path,
    *,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
    git_fetch: Callable[[str], bytes] = _fetch_dev_constraints_via_git,
) -> Path:
    """Download ``homeassistant/package_constraints.txt`` from ``home-assistant/core@<dev_ref>``.

    Tries ``raw.githubusercontent.com`` first and falls back to a shallow blobless
    git fetch when the raw endpoint fails (for example HTTP 429 rate limits) or
    returns an empty payload.
    """
    safe_ref = sanitize_git_ref(dev_ref)
    url = f"{DEV_CONSTRAINTS_URL_PREFIX}{safe_ref}/{CONSTRAINTS_MEMBER}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "MyHOME-CI (https://github.com/OpenWebNet-HA/MyHOME)"},
    )
    payload: bytes | None = None
    http_error: str | None = None
    try:
        with urlopen(req, timeout=30) as resp:
            raw_payload = resp.read()
        if isinstance(raw_payload, (bytes, bytearray)) and bytes(raw_payload).strip():
            payload = bytes(raw_payload)
        else:
            http_error = f"Fetched {CONSTRAINTS_MEMBER} from {url} is empty"
    except (OSError, urllib.error.URLError) as err:
        http_error = f"Failed to fetch {CONSTRAINTS_MEMBER} from {url}: {err}"

    if payload is None:
        print(
            "::notice title=Home Assistant constrained deps::"
            f"{http_error}; falling back to shallow blobless git fetch of "
            f"{DEV_REPO_URL}@{safe_ref}.",
            flush=True,
        )
        try:
            payload = git_fetch(safe_ref)
        except InstallError as git_err:
            raise InstallError(f"{http_error}; {git_err}") from git_err
        if not isinstance(payload, (bytes, bytearray)) or not bytes(payload).strip():
            raise InstallError(
                f"{http_error}; git fallback returned empty {CONSTRAINTS_MEMBER}"
            )
        payload = bytes(payload)

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(payload)
    return destination


def default_runner(cmd: list[str]) -> int:
    """Execute ``cmd`` and return its exit code."""
    print(f"[install_ha_test_deps] {' '.join(cmd)}", flush=True)
    env: dict[str, str] | None = None
    if cmd[1:4] == ["-m", "pip", "download"] and "PIP_CONSTRAINT" in os.environ:
        env = {k: v for k, v in os.environ.items() if k != "PIP_CONSTRAINT"}
    return subprocess.run(cmd, check=False, env=env).returncode


def install_dependencies(
    *,
    channel: str = "stable",
    extra_deps: Sequence[str] = (),
    pyproject_path: Path | None = None,
    harness_req: str | None = None,
    ha_spec: str | None = None,
    dev_ref: str = DEFAULT_DEV_REF,
    no_harness: bool = False,
    constraints_out: Path | None = None,
    python: str = sys.executable,
    work_dir: Path | None = None,
    run: Runner = default_runner,
    fetch_dev_constraints: ConstraintsFetcher = fetch_dev_package_constraints,
) -> Path | None:
    """Resolve Home Assistant's package constraints and install HA + harness + extra deps."""
    if channel not in VALID_CHANNELS:
        raise InstallError(
            f"Unsupported channel {channel!r}; expected one of {', '.join(VALID_CHANNELS)}"
        )

    explicit_ha_spec = ha_spec.strip() if ha_spec and ha_spec.strip() else None
    needs_harness_req = (not no_harness) or (
        channel == "stable" and explicit_ha_spec is None
    )

    resolved_harness_req = ""
    resolved_harness_pkg = DEFAULT_HARNESS_REQ
    if needs_harness_req:
        resolved_pyproject = (
            DEFAULT_PYPROJECT if pyproject_path is None else pyproject_path
        )
        resolved_harness_req = (
            harness_req.strip()
            if harness_req and harness_req.strip()
            else select_harness_requirement(resolved_pyproject)
        )
        resolved_harness_pkg = (
            requirement_name(resolved_harness_req) or DEFAULT_HARNESS_REQ
        )

    with tempfile.TemporaryDirectory(prefix="myhome-ha-deps-", dir=work_dir) as tmp:
        wheel_dir = Path(tmp)
        constraints_dest = (
            constraints_out
            if constraints_out is not None
            else wheel_dir / "package_constraints.txt"
        )

        if channel == "stable":
            install_wheels: list[str] = []
            if no_harness and explicit_ha_spec is not None:
                target_ha_req = explicit_ha_spec
            else:
                rc = run(
                    [
                        python,
                        "-m",
                        "pip",
                        "download",
                        "--no-deps",
                        "--only-binary=:all:",
                        "--dest",
                        str(wheel_dir),
                        resolved_harness_req,
                    ]
                )
                if rc != 0:
                    raise InstallError(
                        f"Failed to download harness wheel for {resolved_harness_req!r} (exit {rc})"
                    )

                harness_wheel = find_wheel(wheel_dir, resolved_harness_pkg)
                target_ha_req = (
                    explicit_ha_spec
                    if explicit_ha_spec is not None
                    else read_homeassistant_requirement(harness_wheel)
                )
                if not no_harness:
                    install_wheels.append(str(harness_wheel))

            rc = run(
                [
                    python,
                    "-m",
                    "pip",
                    "download",
                    "--no-deps",
                    "--only-binary=:all:",
                    "--dest",
                    str(wheel_dir),
                    target_ha_req,
                ]
            )
            if rc != 0:
                raise InstallError(
                    f"Failed to download Home Assistant wheel for {target_ha_req!r} (exit {rc})"
                )

            ha_wheel = find_wheel(wheel_dir, "homeassistant")
            constraints_file = extract_package_constraints(ha_wheel, constraints_dest)
            install_wheels.append(str(ha_wheel))

            rc = run(
                [
                    python,
                    "-m",
                    "pip",
                    "install",
                    "-c",
                    str(constraints_file),
                    *install_wheels,
                    *extra_deps,
                ]
            )
            if rc != 0:
                raise InstallError(
                    f"Failed to install constrained stable Home Assistant dependencies (exit {rc})"
                )

        elif channel == "beta":
            target_ha_req = (
                explicit_ha_spec if explicit_ha_spec is not None else "homeassistant"
            )
            rc = run(
                [
                    python,
                    "-m",
                    "pip",
                    "download",
                    "--no-deps",
                    "--only-binary=:all:",
                    "--pre",
                    "--dest",
                    str(wheel_dir),
                    target_ha_req,
                ]
            )
            if rc != 0:
                raise InstallError(
                    f"Failed to download Home Assistant beta wheel for {target_ha_req!r} (exit {rc})"
                )

            ha_wheel = find_wheel(wheel_dir, "homeassistant")
            constraints_file = extract_package_constraints(ha_wheel, constraints_dest)

            rc = run(
                [
                    python,
                    "-m",
                    "pip",
                    "install",
                    "-c",
                    str(constraints_file),
                    str(ha_wheel),
                    *extra_deps,
                ]
            )
            if rc != 0:
                raise InstallError(
                    f"Failed to install constrained beta Home Assistant dependencies (exit {rc})"
                )

            if not no_harness:
                rc = run(
                    [python, "-m", "pip", "install", "--no-deps", resolved_harness_req]
                )
                if rc != 0:
                    raise InstallError(
                        f"Failed to install harness {resolved_harness_req!r} with --no-deps (exit {rc})"
                    )

        else:  # channel == "dev"
            safe_ref = sanitize_git_ref(dev_ref)
            target_ha_req = (
                explicit_ha_spec
                if explicit_ha_spec is not None
                else f"git+{DEV_REPO_URL}@{safe_ref}"
            )
            constraints_file = fetch_dev_constraints(safe_ref, constraints_dest)

            rc = run(
                [
                    python,
                    "-m",
                    "pip",
                    "install",
                    "-c",
                    str(constraints_file),
                    target_ha_req,
                    *extra_deps,
                ]
            )
            if rc != 0:
                raise InstallError(
                    f"Failed to install constrained dev Home Assistant dependencies (exit {rc})"
                )

            if not no_harness:
                rc = run(
                    [python, "-m", "pip", "install", "--no-deps", resolved_harness_req]
                )
                if rc != 0:
                    raise InstallError(
                        f"Failed to install harness {resolved_harness_req!r} with --no-deps (exit {rc})"
                    )

    return constraints_out


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--channel",
        choices=VALID_CHANNELS,
        default="stable",
        help="Home Assistant distribution channel to install (default: stable)",
    )
    parser.add_argument(
        "--harness",
        default=None,
        help="Override pytest harness requirement (defaults to pyproject.toml)",
    )
    parser.add_argument(
        "--ha-spec",
        default=None,
        help="Override Home Assistant package requirement or VCS URL",
    )
    parser.add_argument(
        "--dev-ref",
        default=DEFAULT_DEV_REF,
        help="Git ref on home-assistant/core for --channel dev (default: dev)",
    )
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=DEFAULT_PYPROJECT,
        help="Path to pyproject.toml for harness selection",
    )
    parser.add_argument(
        "--constraints-out",
        type=Path,
        default=None,
        help="Optional path to persist the extracted/fetched package_constraints.txt",
    )
    parser.add_argument(
        "--no-harness",
        action="store_true",
        help="Install Home Assistant and extra dependencies without installing the pytest harness",
    )
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="Python interpreter to invoke pip with",
    )
    parser.add_argument(
        "extra_deps",
        nargs="*",
        help="Additional pip requirements installed under Home Assistant constraints",
    )
    args = parser.parse_args(argv)

    try:
        install_dependencies(
            channel=args.channel,
            extra_deps=args.extra_deps,
            pyproject_path=args.pyproject,
            harness_req=args.harness,
            ha_spec=args.ha_spec,
            dev_ref=args.dev_ref,
            no_harness=args.no_harness,
            constraints_out=args.constraints_out,
            python=args.python,
        )
    except InstallError as err:
        print(f"::error title=Home Assistant constrained deps::{err}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
