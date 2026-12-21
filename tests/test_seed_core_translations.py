"""Unit tests for scripts/seed_core_translations.py habluetooth >= 10 plugins.py bridge."""
from __future__ import annotations

import asyncio
import json
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

import scripts.seed_core_translations as seed_mod

SYNTHETIC_PLUGINS_PY = '''"""Synthetic pytest_homeassistant_custom_component/plugins.py."""
from collections.abc import Generator
from unittest.mock import AsyncMock, patch
import pytest


@pytest.fixture(autouse=True, scope="session")
def mock_bluetooth_adapters() -> Generator[None]:
    """Fixture to mock bluetooth adapters."""
    with (
        patch("habluetooth.util.recover_adapter"),
        patch("bluetooth_auto_recovery.recover_adapter"),
    ):
        yield
'''


def _install_fake_bt_modules(
    monkeypatch: pytest.MonkeyPatch,
    *,
    has_recover_adapter: bool,
    has_recover_adapter_with_result: bool,
    has_adapter_recovery_result: bool,
) -> tuple[types.ModuleType, types.ModuleType]:
    """Install isolated synthetic habluetooth.util & bluetooth_auto_recovery modules."""
    habluetooth_pkg = types.ModuleType("habluetooth")
    habluetooth_util = types.ModuleType("habluetooth.util")
    if has_recover_adapter:

        async def _orig_recover_adapter(*args: Any, **kwargs: Any) -> bool:
            return True

        habluetooth_util.recover_adapter = _orig_recover_adapter  # type: ignore[attr-defined]
    if has_recover_adapter_with_result:

        async def _orig_recover_adapter_with_result(*args: Any, **kwargs: Any) -> Any:
            return "orig"

        habluetooth_util.recover_adapter_with_result = _orig_recover_adapter_with_result  # type: ignore[attr-defined]
    habluetooth_pkg.util = habluetooth_util  # type: ignore[attr-defined]

    bar_pkg = types.ModuleType("bluetooth_auto_recovery")

    async def _orig_bar_recover_adapter(*args: Any, **kwargs: Any) -> bool:
        return True

    bar_pkg.recover_adapter = _orig_bar_recover_adapter  # type: ignore[attr-defined]
    if has_adapter_recovery_result:

        @dataclass(frozen=True)
        class AdapterRecoveryResult:
            recovered: bool
            adapter: str | None

        bar_pkg.AdapterRecoveryResult = AdapterRecoveryResult  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "habluetooth", habluetooth_pkg)
    monkeypatch.setitem(sys.modules, "habluetooth.util", habluetooth_util)
    monkeypatch.setitem(sys.modules, "bluetooth_auto_recovery", bar_pkg)
    return habluetooth_util, bar_pkg


def _exec_patched_fixture(patched_source: str) -> Any:
    """Compile and return the unwrapped mock_bluetooth_adapters generator function."""
    ns: dict[str, Any] = {
        "AsyncMock": AsyncMock,
        "patch": patch,
    }
    exec(compile(patched_source, "<patched_plugins>", "exec"), ns)
    fixture = ns["mock_bluetooth_adapters"]
    if hasattr(fixture, "_get_wrapped_function"):
        return fixture._get_wrapped_function()
    return getattr(fixture, "__wrapped__", fixture)


def test_replace_legacy_habluetooth_recover_patch_rewrites_and_is_idempotent() -> None:
    """Rewrites patch('habluetooth.util.recover_adapter') once and is a no-op on rerun."""
    patched = seed_mod._replace_legacy_habluetooth_recover_patch(SYNTHETIC_PLUGINS_PY)
    assert patched is not None
    assert "def _patch_habluetooth_recover_adapter():" in patched
    assert "_patch_habluetooth_recover_adapter()," in patched
    assert 'patch("habluetooth.util.recover_adapter"),' not in patched
    assert 'patch("bluetooth_auto_recovery.recover_adapter"),' in patched

    # Second pass is a strict no-op (100% idempotent).
    assert seed_mod._replace_legacy_habluetooth_recover_patch(patched) is None


def test_replace_legacy_habluetooth_recover_patch_handles_multiline_and_noop_cases() -> None:
    """Handles multiline/single-quoted calls, UTF-8 comments, already-updated files, and syntax errors."""
    multiline = (
        "# café comment\n"
        "def mock_bluetooth_adapters():\n"
        "    with (\n"
        "        # résumé\n"
        "        patch(\n"
        "            'habluetooth.util.recover_adapter'\n"
        "        ),\n"
        "    ):\n"
        "        yield\n"
    )
    patched = seed_mod._replace_legacy_habluetooth_recover_patch(multiline)
    assert patched is not None
    assert "_patch_habluetooth_recover_adapter()," in patched
    assert seed_mod._replace_legacy_habluetooth_recover_patch(patched) is None

    already_updated = (
        "def mock_bluetooth_adapters():\n"
        '    with patch("habluetooth.util.recover_adapter_with_result"):\n'
        "        yield\n"
    )
    assert seed_mod._replace_legacy_habluetooth_recover_patch(already_updated) is None
    assert seed_mod._replace_legacy_habluetooth_recover_patch("def broken(:\n") is None


def test_patched_mock_bluetooth_adapters_works_on_habluetooth_lt_10(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On habluetooth < 10, patched mock_bluetooth_adapters patches habluetooth.util.recover_adapter."""
    patched = seed_mod._replace_legacy_habluetooth_recover_patch(SYNTHETIC_PLUGINS_PY)
    assert patched is not None
    fixture_fn = _exec_patched_fixture(patched)

    habluetooth_util, _bar_pkg = _install_fake_bt_modules(
        monkeypatch,
        has_recover_adapter=True,
        has_recover_adapter_with_result=False,
        has_adapter_recovery_result=False,
    )
    original_fn = habluetooth_util.recover_adapter

    gen = fixture_fn()
    next(gen)
    try:
        assert habluetooth_util.recover_adapter is not original_fn
    finally:
        with pytest.raises(StopIteration):
            next(gen)
    assert habluetooth_util.recover_adapter is original_fn


def test_patched_mock_bluetooth_adapters_works_on_habluetooth_ge_10_with_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On habluetooth >= 10, patches async recover_adapter_with_result returning AdapterRecoveryResult(False, None)."""
    patched = seed_mod._replace_legacy_habluetooth_recover_patch(SYNTHETIC_PLUGINS_PY)
    assert patched is not None
    fixture_fn = _exec_patched_fixture(patched)

    habluetooth_util, bar_pkg = _install_fake_bt_modules(
        monkeypatch,
        has_recover_adapter=False,
        has_recover_adapter_with_result=True,
        has_adapter_recovery_result=True,
    )
    original_fn = habluetooth_util.recover_adapter_with_result

    gen = fixture_fn()
    next(gen)
    try:
        assert habluetooth_util.recover_adapter_with_result is not original_fn
        result = asyncio.run(
            habluetooth_util.recover_adapter_with_result(0, "00:00:00:00:00:01")
        )
        assert result == bar_pkg.AdapterRecoveryResult(False, None)
    finally:
        with pytest.raises(StopIteration):
            next(gen)
    assert habluetooth_util.recover_adapter_with_result is original_fn


def test_patched_mock_bluetooth_adapters_handles_missing_result_type_or_neither_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falls back cleanly if AdapterRecoveryResult is absent or neither symbol exists."""
    patched = seed_mod._replace_legacy_habluetooth_recover_patch(SYNTHETIC_PLUGINS_PY)
    assert patched is not None
    fixture_fn = _exec_patched_fixture(patched)

    # 1. recover_adapter_with_result exists, AdapterRecoveryResult does not
    habluetooth_util, _ = _install_fake_bt_modules(
        monkeypatch,
        has_recover_adapter=False,
        has_recover_adapter_with_result=True,
        has_adapter_recovery_result=False,
    )
    orig = habluetooth_util.recover_adapter_with_result
    gen = fixture_fn()
    next(gen)
    try:
        assert habluetooth_util.recover_adapter_with_result is not orig
    finally:
        with pytest.raises(StopIteration):
            next(gen)

    # 2. Neither recover_adapter nor recover_adapter_with_result exists (nullcontext fallback)
    _install_fake_bt_modules(
        monkeypatch,
        has_recover_adapter=False,
        has_recover_adapter_with_result=False,
        has_adapter_recovery_result=False,
    )
    gen2 = fixture_fn()
    next(gen2)
    with pytest.raises(StopIteration):
        next(gen2)


def test_patch_pytest_ha_custom_component_patches_plugins_py_independently_and_on_real_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_patch_pytest_ha_custom_component patches plugins.py without requiring common.py and handles real plugins.py."""
    import pytest_homeassistant_custom_component as phcc

    real_plugins_path = Path(phcc.__file__).parent / "plugins.py"
    real_plugins_src = real_plugins_path.read_text(encoding="utf-8")

    fake_pkg = tmp_path / "phcc"
    fake_pkg.mkdir()
    fake_init = fake_pkg / "__init__.py"
    fake_init.write_text("", encoding="utf-8")
    fake_plugins = fake_pkg / "plugins.py"
    fake_plugins.write_text(real_plugins_src, encoding="utf-8")

    monkeypatch.setattr(phcc, "__file__", str(fake_init))
    seed_mod._patch_pytest_ha_custom_component()

    patched_once = fake_plugins.read_text(encoding="utf-8")
    if 'patch("habluetooth.util.recover_adapter")' in real_plugins_src:
        assert "def _patch_habluetooth_recover_adapter():" in patched_once
        assert "_patch_habluetooth_recover_adapter()," in patched_once

    # Running again must be completely idempotent.
    seed_mod._patch_pytest_ha_custom_component()
    assert fake_plugins.read_text(encoding="utf-8") == patched_once


def test_main_fast_path_still_patches_plugins_when_no_en_json_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """main() still invokes _patch_pytest_ha_custom_component() when all en.json files already exist."""
    import homeassistant
    import pytest_homeassistant_custom_component as phcc

    fake_ha_pkg = tmp_path / "homeassistant"
    comp_dir = fake_ha_pkg / "components" / "light"
    trans_dir = comp_dir / "translations"
    trans_dir.mkdir(parents=True)
    fake_ha_init = fake_ha_pkg / "__init__.py"
    fake_ha_init.write_text("", encoding="utf-8")
    (comp_dir / "strings.json").write_text(json.dumps({"title": "Light"}), encoding="utf-8")
    existing_en = json.dumps({"title": "Existing Light"}) + "\n"
    en_json_path = trans_dir / "en.json"
    en_json_path.write_text(existing_en, encoding="utf-8")

    fake_phcc_pkg = tmp_path / "phcc"
    fake_phcc_pkg.mkdir()
    fake_phcc_init = fake_phcc_pkg / "__init__.py"
    fake_phcc_init.write_text("", encoding="utf-8")
    fake_plugins = fake_phcc_pkg / "plugins.py"
    fake_plugins.write_text(SYNTHETIC_PLUGINS_PY, encoding="utf-8")

    monkeypatch.setattr(homeassistant, "__file__", str(fake_ha_init))
    monkeypatch.setattr(phcc, "__file__", str(fake_phcc_init))

    rc = seed_mod.main()
    assert rc == 0
    out = capsys.readouterr().out
    assert "seeded translations/en.json for 0 core component(s) (of 1 with strings.json)" in out
    assert en_json_path.read_text(encoding="utf-8") == existing_en
    patched_plugins = fake_plugins.read_text(encoding="utf-8")
    assert "def _patch_habluetooth_recover_adapter():" in patched_plugins
    assert "_patch_habluetooth_recover_adapter()," in patched_plugins
