#!/usr/bin/env python3
"""OWNd Protocol Engine Smoke Test Runner.

Verifies the integration and protocol engine health of OWNd across:
1. Pinned release (the exact OWNd== pin in manifest.json)
2. Latest published PyPI release (pip install --pre -U OWNd)
3. Upstream development version (git+https://github.com/OpenWebNet-HA/OWNd.git@master)

Executes 6 comprehensive validation gates:
- Gate 1: Metadata & Version Lockstep Audit
- Gate 2: OpenWebNet Golden Corpus Conformance (one fixture per tests/golden/corpus.json entry)
- Gate 3: Integration Platform Import Cleanliness
- Gate 4: Mock Gateway TCP Handshake & Asynchronous Event Loopback
- Gate 5: Firmware Oracle Conformance (parser resilience on real firmware outputs & rejection guarantees)
- Gate 6: Integration worker using the installed OWNd send API
"""

import argparse
import asyncio
import importlib.metadata
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

MANIFEST_JSON = REPO_ROOT / "custom_components" / "myhome" / "manifest.json"


def get_pinned_version() -> str:
    """Extract the exact OWNd pin from manifest.json (the single source of truth)."""
    manifest = json.loads(MANIFEST_JSON.read_text(encoding="utf-8"))
    pins = [r for r in manifest.get("requirements", []) if re.fullmatch(r"OWNd==[0-9][0-9A-Za-z.]*", r)]
    if len(pins) != 1:
        raise ValueError(
            f"manifest.json must contain exactly one exact OWNd== pin, found: {manifest.get('requirements')}"
        )
    return pins[0].split("==", 1)[1]


def run_cmd(
    cmd: List[str],
    check: bool = True,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    """Execute command with formatted logging."""
    print(f"[EXEC] {' '.join(cmd)}")
    existing_pp = os.environ.get("PYTHONPATH", "")
    pythonpath = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    env = {**os.environ, "PYTHONPATH": pythonpath, "OWND_SMOKE_TEST": "1"}
    if extra_env:
        env.update(extra_env)
    return subprocess.run(cmd, check=check, text=True, cwd=str(REPO_ROOT), env=env)


def is_pypi_released(package: str, version: str) -> bool:
    """Check if a specific package version has been published to PyPI."""
    try:
        import urllib.request

        url = f"https://pypi.org/pypi/{package}/json"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "MyHOME-Smoke-CI (https://github.com/OpenWebNet-HA/MyHOME)"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                releases = data.get("releases", {})
                return version in releases
    except Exception:
        pass
    return False


_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def _sanitize_git_ref(raw_ref: str | None) -> str:
    """Return ``raw_ref`` when it is a safe git ref name, else ``'master'``."""
    candidate = (raw_ref or "").strip()
    if not candidate or ".." in candidate or not _SAFE_REF_RE.fullmatch(candidate):
        return "master"
    return candidate


def _ha_constraint_args() -> List[str]:
    """Return ['-c', path] when Home Assistant package_constraints.txt exists."""
    try:
        import homeassistant

        constraints = Path(homeassistant.__file__).resolve().parent / "package_constraints.txt"
        if constraints.is_file():
            return ["-c", str(constraints)]
    except Exception:
        pass
    return []


def install_target(target: str, pinned_version: str, dev_ref: str = None) -> Tuple[bool, bool]:
    """Install the specified OWNd target.

    Returns (success, dev_fallback).
    """
    print(f"\n--- Installing OWNd target: '{target}' ---")
    constraint_args = _ha_constraint_args()
    if target == "pinned":
        cmd = [sys.executable, "-m", "pip", "install", *constraint_args, f"OWNd=={pinned_version}"]
        res = run_cmd(cmd, check=False)
        if res.returncode == 0:
            return True, False

        # Check if the pinned version has not yet been released to PyPI (e.g. PR development branch)
        if not is_pypi_released("OWNd", pinned_version):
            print(f"\n[NOTICE] Pinned OWNd=={pinned_version} is not yet published to PyPI.")
            print("Falling back to installing development OWNd so PR validation can proceed...")
            dev_ok, _ = install_target("dev", pinned_version, dev_ref=dev_ref)
            return dev_ok, True
        return False, False
    elif target == "latest":
        if not is_pypi_released("OWNd", pinned_version):
            print(f"\n[NOTICE] Pinned OWNd=={pinned_version} is not yet published to PyPI (latest PyPI release is older).")
            print("Falling back to installing development OWNd so PR validation can proceed...")
            dev_ok, _ = install_target("dev", pinned_version, dev_ref=dev_ref)
            return dev_ok, True
        cmd = [sys.executable, "-m", "pip", "install", *constraint_args, "--pre", "-U", "OWNd"]
        res = run_cmd(cmd, check=False)
        return res.returncode == 0, False
    elif target == "dev":
        raw_ref = (
            dev_ref
            or os.environ.get("OWND_REF")
            or os.environ.get("GITHUB_HEAD_REF")
            or os.environ.get("GITHUB_REF_NAME")
        )
        ref = _sanitize_git_ref(raw_ref)
        deps_res = run_cmd(
            [sys.executable, "-m", "pip", "install", *constraint_args, "aiohttp", "defusedxml", "serialx>=1.8.2"],
            check=False,
        )
        if deps_res.returncode != 0:
            return False, False
        print(f"Attempting to install OWNd@{ref}...")
        cmd = [
            sys.executable,
            "-m",
            "pip",
            "install",
            *constraint_args,
            "--force-reinstall",
            "--no-deps",
            f"git+https://github.com/OpenWebNet-HA/OWNd.git@{ref}",
        ]
        res = run_cmd(cmd, check=False)
        if res.returncode == 0 or ref == "master":
            return res.returncode == 0, False
        print(f"[WARN] Failed to install OWNd@{ref}, falling back to master branch...")
        cmd = [
            sys.executable,
            "-m",
            "pip",
            "install",
            *constraint_args,
            "--force-reinstall",
            "--no-deps",
            "git+https://github.com/OpenWebNet-HA/OWNd.git@master",
        ]
        res = run_cmd(cmd, check=False)
        return res.returncode == 0, False
    else:
        raise ValueError(f"Unknown target: {target}")


def verify_metadata(target: str, pinned_version: str, dev_fallback: bool = False) -> Tuple[bool, str]:
    """Gate 1: Verify version and manifest lockstep."""
    try:
        installed_ver = importlib.metadata.version("OWNd")
    except Exception as err:
        return False, f"Failed to retrieve OWNd package version: {err}"

    manifest = json.loads(MANIFEST_JSON.read_text(encoding="utf-8"))
    reqs = manifest.get("requirements", [])
    expected_req = f"OWNd=={pinned_version}"

    if expected_req not in reqs:
        return False, f"manifest.json does not contain '{expected_req}' (found: {reqs})"

    if target == "pinned" and not dev_fallback and installed_ver != pinned_version:
        if not is_pypi_released("OWNd", pinned_version):
            dev_fallback = True

    if target == "pinned" and not dev_fallback and installed_ver != pinned_version:
        return False, f"Installed OWNd ({installed_ver}) does not match pinned version ({pinned_version})"

    if dev_fallback:
        return True, f"Installed OWNd: {installed_ver} (dev fallback for unreleased {expected_req}; manifest lockstep confirmed)"

    return True, f"Installed OWNd: {installed_ver} (manifest required: {expected_req})"


def verify_golden_corpus() -> Tuple[bool, str]:
    """Gate 2: Run Golden Corpus Validation, Sync, Privacy & Trace-Shape Coverage."""
    check_res = run_cmd([sys.executable, "tools/golden/validate_corpus.py", "--check"], check=False)
    if check_res.returncode != 0:
        return False, "tools/golden/validate_corpus.py --check failed (corpus.json out of sync or schema error)"

    sync_res = run_cmd([sys.executable, "scripts/sync_golden_corpus.py", "--check"], check=False)
    if sync_res.returncode != 0:
        return False, "scripts/sync_golden_corpus.py --check failed (Staged-Superset drift detected)"

    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "--noconftest",
        "-o",
        "addopts=",
        "-p",
        "no:homeassistant_custom_component",
        "-p",
        "no:pytest_homeassistant_custom_component",
        "tests/test_golden_conformance.py",
        "tests/test_golden_privacy.py",
        "-q",
    ]
    res = run_cmd(cmd, check=False)
    if res.returncode != 0:
        return False, "test_golden_conformance.py / test_golden_privacy.py failed against installed OWNd"

    shape_res = run_cmd([sys.executable, "tools/golden/check_trace_shape_coverage.py"], check=False)
    if shape_res.returncode != 0:
        return False, "tools/golden/check_trace_shape_coverage.py failed (uncovered trace shape or stale ratchet)"

    try:
        count = len(json.loads((REPO_ROOT / "tests" / "golden" / "corpus.json").read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        count = "all"
    return True, f"{count} Golden Corpus fixtures verified (schema, sync, privacy, conformance & trace-shape ratchet passed)"


def verify_platform_imports() -> Tuple[bool, str]:
    """Gate 3: Verify integration platform import cleanliness."""
    platforms = [
        "myhome", "myhome.const", "myhome.gateway", "myhome.gateway_serial",
        "myhome.zigbee_inventory", "myhome.trace_recorder", "myhome.frame_safety",
        "myhome.services", "myhome.light", "myhome.switch", "myhome.cover",
        "myhome.climate", "myhome.sensor", "myhome.binary_sensor", "myhome.button",
        "myhome.number", "myhome.lock", "myhome.alarm_control_panel",
        "myhome.media_player", "myhome.diagnostics", "myhome.websocket",
    ]
    sys.path.insert(0, str(REPO_ROOT))
    for p in platforms:
        mod_name = f"custom_components.{p}"
        try:
            __import__(mod_name)
        except Exception as err:
            return False, f"Failed to import {mod_name}: {err}"
    return True, f"All {len(platforms)} integration platforms imported cleanly without symbol or deprecation errors"


async def run_loopback_async() -> Tuple[bool, str]:
    """Gate 4: Test mock gateway TCP handshake and event loopback."""
    from OWNd.message import OWNLightingCommand, OWNLightingEvent, OWNMessage

    from tests.mock_gateway_harness import MockGatewayHarness

    harness = MockGatewayHarness()
    port = await harness.start()

    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)

        # 1. Initial ACK from gateway
        ack = await asyncio.wait_for(reader.readexactly(6), timeout=5.0)
        if ack != b"*#*1##":
            return False, f"Expected initial ACK b'*#*1##', received {ack!r}"

        # 2. Command session handshake
        writer.write(b"*99*0##")
        await writer.drain()
        ack = await asyncio.wait_for(reader.readexactly(6), timeout=5.0)
        if ack != b"*#*1##":
            return False, f"Expected command session ACK b'*#*1##', received {ack!r}"

        # 3. Send lighting command frame
        writer.write(b"*1*1*11##")
        await writer.drain()
        ack = await asyncio.wait_for(reader.readexactly(6), timeout=5.0)
        if ack != b"*#*1##":
            return False, f"Expected command ACK b'*#*1##', received {ack!r}"

        # 4. Parse frame using installed OWNd
        parsed = OWNMessage.parse("*1*1*11##")
        if not isinstance(parsed, (OWNLightingCommand, OWNLightingEvent)):
            return False, f"OWNMessage.parse('*1*1*11##') produced unexpected type: {type(parsed)}"
        if getattr(parsed, "who", None) != 1 or getattr(parsed, "where", None) != "11":
            return False, f"Parsed message attributes invalid: who={getattr(parsed, 'who', None)}, where={getattr(parsed, 'where', None)}"

        writer.close()
        await writer.wait_closed()
        return True, "Mock gateway TCP handshake (*99*0##) & frame roundtrip verified successfully"
    except Exception as err:
        return False, f"Mock gateway loopback failed: {err}"
    finally:
        await harness.stop()


def verify_firmware_oracle(target: str = "pinned") -> Tuple[bool, str]:
    """Gate 5: Run Firmware Oracle Conformance Suite."""
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "--noconftest",
        "-o",
        "addopts=",
        "-p",
        "no:homeassistant_custom_component",
        "-p",
        "no:pytest_homeassistant_custom_component",
        "tests/test_firmware_oracle_conformance.py",
        "-q",
    ]
    res = run_cmd(cmd, check=False, extra_env={"OWND_SMOKE_TARGET": target})
    if res.returncode != 0:
        return False, "test_firmware_oracle_conformance.py failed against installed OWNd"
    try:
        data = json.loads((REPO_ROOT / "tests" / "golden" / "firmware_oracle.json").read_text(encoding="utf-8"))
        count = data.get("total_unique_inputs", "all")
        gws = len(data.get("gateways", []))
    except Exception:
        count, gws = "all", "all"
    return True, f"{count} oracle inputs checked across {gws} firmware targets (parser extraction & rejection guarantees verified)"


def verify_command_worker() -> Tuple[bool, str]:
    """Exercise the integration worker against the actual installed send API."""
    result = run_cmd([
        sys.executable, "-m", "pytest", "tests/test_gateway_send_compat.py", "-q",
    ], check=False)
    if result.returncode != 0:
        return False, "The command worker is incompatible with the installed OWNd send API"
    return True, "Real OWNd command/status send and ACK processing passed"


def run_smoke_suite(target: str, skip_install: bool = False, dev_ref: str = None) -> bool:
    """Execute all smoke test gates for the specified target."""
    pinned = get_pinned_version()
    print(f"\n{'='*75}")
    print(f"🚀 STARTING OWND SMOKE TEST: Target '{target}' (Pinned: {pinned})")
    print(f"{'='*75}")

    dev_fallback = False
    if not skip_install:
        install_ok, dev_fallback = install_target(target, pinned, dev_ref=dev_ref)
        if not install_ok:
            print(f"❌ FAILED: Unable to install OWNd target '{target}'")
            return False
    elif target in ("pinned", "latest"):
        try:
            if importlib.metadata.version("OWNd") != pinned and not is_pypi_released("OWNd", pinned):
                dev_fallback = True
        except Exception:
            pass

    gates = [
        ("Gate 1: Metadata & Version Lockstep", lambda: verify_metadata(target, pinned, dev_fallback=dev_fallback)),
        ("Gate 2: Golden Corpus Conformance", verify_golden_corpus),
        ("Gate 3: Platform Import Cleanliness", verify_platform_imports),
        ("Gate 4: Mock Gateway TCP Handshake & Loopback", lambda: asyncio.run(run_loopback_async())),
        ("Gate 5: Firmware Oracle Conformance", lambda: verify_firmware_oracle(target=target)),
        ("Gate 6: Installed Command API", verify_command_worker),
    ]

    all_passed = True
    results = []
    for gate_name, gate_func in gates:
        print(f"\n[RUNNING] {gate_name}...")
        try:
            passed, msg = gate_func()
        except Exception as err:
            passed = False
            msg = f"Unexpected exception: {err}"

        results.append((gate_name, passed, msg))
        if passed:
            print(f"  ✅ PASS: {msg}")
        else:
            print(f"  ❌ FAIL: {msg}")
            all_passed = False

    print(f"\n{'='*75}")
    print(f"📋 SUMMARY REPORT: Target '{target}'")
    print(f"{'='*75}")
    for name, passed, msg in results:
        status_icon = "✅ PASS" if passed else "❌ FAIL"
        print(f"  {status_icon} | {name}: {msg}")
    print(f"{'='*75}\n")

    return all_passed


def main():
    parser = argparse.ArgumentParser(description="OWNd Protocol Engine Smoke Test Runner.")
    parser.add_argument(
        "--target",
        choices=["pinned", "latest", "dev", "all"],
        default="pinned",
        help="OWNd distribution target to test (default: pinned)",
    )
    parser.add_argument(
        "--dev-ref",
        default=None,
        help="Git ref (branch or tag) to install for dev target (default: current branch or master)",
    )
    parser.add_argument(
        "--skip-install",
        action="store_true",
        help="Skip pip installation and test currently installed OWNd",
    )
    args = parser.parse_args()

    targets = ["pinned", "latest", "dev"] if args.target == "all" else [args.target]
    overall_success = True

    for t in targets:
        if not run_smoke_suite(t, skip_install=args.skip_install, dev_ref=args.dev_ref):
            overall_success = False
            if t != "dev":
                break

    sys.exit(0 if overall_success else 1)


if __name__ == "__main__":
    main()
