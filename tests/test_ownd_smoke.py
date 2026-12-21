"""Tests for scripts/run_ownd_smoke.py and unpinned smoke-target gating."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from scripts import run_ownd_smoke
from tests import test_firmware_oracle_conformance as oracle_tests


@pytest.mark.parametrize("target", ["pinned", "latest", "dev"])
def test_verify_firmware_oracle_forwards_smoke_target(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """Gate 5 forwards OWND_SMOKE_TARGET so oracle tests know which target is running."""
    captured: dict[str, Any] = {}

    def _fake_run_cmd(
        cmd: list[str],
        check: bool = True,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["check"] = check
        captured["extra_env"] = extra_env
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(run_ownd_smoke, "run_cmd", _fake_run_cmd)

    passed, _msg = run_ownd_smoke.verify_firmware_oracle(target=target)

    assert passed is True
    assert captured["check"] is False
    assert captured["extra_env"] == {"OWND_SMOKE_TARGET": target}
    assert "tests/test_firmware_oracle_conformance.py" in captured["cmd"]
    assert ["-p", "no:homeassistant"] == captured["cmd"][
        captured["cmd"].index("-p") : captured["cmd"].index("-p") + 2
    ]
    assert "no:homeassistant_custom_component" not in captured["cmd"]
    assert "no:pytest_homeassistant_custom_component" not in captured["cmd"]


def test_verify_golden_corpus_disables_real_homeassistant_pytest_plugin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate 2 passes -p no:homeassistant (the real pytest11 entry point) so HA fixtures never load."""
    import importlib.metadata

    ha_entry_points = [
        ep.name
        for ep in importlib.metadata.entry_points(group="pytest11")
        if ep.value.startswith(
            ("pytest_homeassistant_custom_component", "pytest_homeassistant")
        )
    ]
    assert ha_entry_points == ["homeassistant"]

    seen_cmds: list[list[str]] = []

    def _fake_run_cmd(
        cmd: list[str],
        check: bool = True,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(run_ownd_smoke, "run_cmd", _fake_run_cmd)

    passed, _msg = run_ownd_smoke.verify_golden_corpus()
    assert passed is True

    pytest_cmd = next(cmd for cmd in seen_cmds if "pytest" in cmd)
    p_idx = pytest_cmd.index("-p")
    assert pytest_cmd[p_idx : p_idx + 2] == ["-p", "no:homeassistant"]
    assert "no:homeassistant_custom_component" not in pytest_cmd
    assert "no:pytest_homeassistant_custom_component" not in pytest_cmd
    assert "tests/test_golden_conformance.py" in pytest_cmd
    assert "tests/test_golden_privacy.py" in pytest_cmd


def test_unpinned_smoke_skip_reason_scopes_only_to_unpinned_smoke_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lockstep runs in regular pytest and 'pinned', and skips only on 'latest'/'dev' smoke targets."""
    for key in ("OWND_SMOKE_TARGET", "OWND_TARGET", "OWND_SMOKE_TEST"):
        monkeypatch.delenv(key, raising=False)

    assert oracle_tests._unpinned_smoke_skip_reason() is None

    # Ambient OWND_TARGET without OWND_SMOKE_TEST must not silence regular pytest runs.
    monkeypatch.setenv("OWND_TARGET", "latest")
    assert oracle_tests._unpinned_smoke_skip_reason() is None

    # Smoke-test fallback with OWND_SMOKE_TEST=1 and OWND_TARGET in ('latest', 'dev').
    monkeypatch.setenv("OWND_SMOKE_TEST", "1")
    for target in ("latest", "dev"):
        monkeypatch.setenv("OWND_TARGET", target)
        reason = oracle_tests._unpinned_smoke_skip_reason()
        assert reason is not None
        assert target in reason

    monkeypatch.setenv("OWND_TARGET", "pinned")
    assert oracle_tests._unpinned_smoke_skip_reason() is None

    # Explicit OWND_SMOKE_TARGET takes precedence regardless of OWND_TARGET.
    monkeypatch.delenv("OWND_SMOKE_TEST", raising=False)
    monkeypatch.setenv("OWND_TARGET", "pinned")
    for target in ("latest", "dev"):
        monkeypatch.setenv("OWND_SMOKE_TARGET", target)
        reason = oracle_tests._unpinned_smoke_skip_reason()
        assert reason is not None
        assert target in reason

    monkeypatch.setenv("OWND_SMOKE_TARGET", "pinned")
    assert oracle_tests._unpinned_smoke_skip_reason() is None


@pytest.mark.parametrize("target", ["latest", "dev"])
def test_gateway_profile_lockstep_skips_on_unpinned_smoke_target(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """Unpinned smoke targets skip pin-lockstep even when installed OWNd profiles differ."""
    import scripts.update_gateway_profiles as ugp

    monkeypatch.setenv("OWND_SMOKE_TARGET", target)
    monkeypatch.setattr(
        ugp,
        "verify_profiles_against_oracle",
        lambda _path: ["F454 pinned_whos disagrees with newer OWNd profile"],
    )

    with pytest.raises(pytest.skip.Exception, match=target):
        oracle_tests.test_gateway_profiles_match_oracle_verdicts()


def test_gateway_profile_lockstep_still_fails_on_pinned_smoke_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pinned smoke target strictly enforces profile/oracle lockstep."""
    import scripts.update_gateway_profiles as ugp

    monkeypatch.setenv("OWND_SMOKE_TARGET", "pinned")
    monkeypatch.setattr(
        ugp,
        "verify_profiles_against_oracle",
        lambda _path: ["F454 pinned_whos disagrees with installed OWNd profile"],
    )

    with pytest.raises(AssertionError, match="F454 pinned_whos disagrees"):
        oracle_tests.test_gateway_profiles_match_oracle_verdicts()


@pytest.mark.parametrize("target", ["latest", "dev"])
@pytest.mark.parametrize("missing_return", ["generic", None])
def test_discovery_profiles_exist_still_enforced_on_unpinned_smoke_targets(
    monkeypatch: pytest.MonkeyPatch, target: str, missing_return: str | None
) -> None:
    """Unpinned smoke targets still fail if OWNd removes or renames a referenced profile."""
    import OWNd.profiles as ownd_profiles

    monkeypatch.setenv("OWND_SMOKE_TARGET", target)
    real_get = ownd_profiles.get_gateway_profile

    def _missing_f454(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "F454":
            return ownd_profiles.GenericGatewayProfile() if missing_return == "generic" else None
        return real_get(name, *args, **kwargs)

    monkeypatch.setattr(ownd_profiles, "get_gateway_profile", _missing_f454)

    with pytest.raises(AssertionError, match="F454"):
        oracle_tests.test_discovery_profiles_exist_in_ownd()
