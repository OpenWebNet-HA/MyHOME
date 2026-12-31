"""Tests for scripts/exception_translation_check.py, validator wiring, and the runtime guard."""
from __future__ import annotations

import ast
import json
import textwrap
from pathlib import Path

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized

from custom_components.myhome.access_policy import AccessDenied
from custom_components.myhome.const import DOMAIN
from custom_components.myhome.cover_calibration import CalibrationCutoff, CalibrationInterrupted
from scripts.exception_translation_check import (
    COMPONENT_REL,
    REQUIRED_LOCALES,
    ExcIndex,
    audit_module_exceptions,
    check_repo_exceptions,
    index_module,
)
from scripts.verify_frenck_standards import audit_python_source, audit_tree
from scripts.verify_ha_standards import (
    ROOT_DIR,
    StandardsChecker,
    check_exception_translations,
    check_service_and_icon_parity,
)

STRINGS = {
    "ok_plain": {"message": "Plain failure"},
    "host_err": {"message": "Host {host} failed ({reason})"},
    "name_only": {"message": "{name}: refused"},
}


def _audit_snippet(code: str, *, rel_path: str = f"{COMPONENT_REL}/mod.py") -> list[tuple[str, str]]:
    idx = ExcIndex()
    index_module(f"{COMPONENT_REL}/const.py", ast.parse('DOMAIN = "myhome"\nGLOBAL_KEY = "ok_plain"\n'), idx)
    tree = ast.parse(textwrap.dedent(code), filename=rel_path)
    index_module(rel_path, tree, idx)
    return [(v.frenck_rule, v.message) for v in audit_module_exceptions(rel_path, tree, exc_index=idx, strings_exceptions=STRINGS).violations]


def test_live_repository_and_validators_pass() -> None:
    """Live repository has 0 exception-translation violations across all 4 required locales."""
    violations, total_sites = check_repo_exceptions(ROOT_DIR)
    assert violations == [] and total_sites >= 175
    checker = StandardsChecker()
    check_exception_translations(checker)
    assert checker.errors == []


@pytest.mark.parametrize("snippet", [
    'def f(ph: dict[str, str]) -> None:\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="host_err", translation_placeholders=ph)\n',
    'def f() -> None:\n    ph = {"host": "1.2.3.4"}\n    ph["reason"] = "timeout"\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="host_err", translation_placeholders=ph)\n',
    'def f() -> None:\n    ph = {"host": "1.2.3.4", "reason": "timeout"}\n    ph.pop("reason")\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="host_err", translation_placeholders=ph)\n',
    'def f(b: dict[str, str]) -> None:\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="host_err", translation_placeholders={**b, "reason": "x"})\n',
    'def f() -> None:\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="name_only", translation_placeholders=dict(wrong="1"))\n',
])
def test_probe1_placeholders_fail_closed_and_unmutated_locals_pass(snippet: str) -> None:
    """Dynamic parameters, dict mutations, unpacking, and wrong dict() keys fail closed; clean locals pass."""
    assert "FRENCK-EXC-02" in [r for r, _ in _audit_snippet(snippet)]
    clean = 'def f() -> None:\n    ph = {"host": "1.2.3.4", "reason": "ok"}\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="host_err", translation_placeholders=ph)\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="name_only", translation_placeholders=dict(name="Door"))\n'
    assert _audit_snippet(clean) == []


@pytest.mark.parametrize("snippet", [
    "class DropKw(HomeAssistantError):\n    def __init__(self, msg: str, **kwargs: object) -> None:\n        super().__init__(msg)\n",
    'class MutKw(HomeAssistantError):\n    def __init__(self, msg: str, **kwargs: object) -> None:\n        kwargs.pop("translation_key", None)\n        super().__init__(msg, **kwargs)\n',
    'class Partial(HomeAssistantError):\n    def __init__(self, msg: str, f: bool = False) -> None:\n        if f:\n            super().__init__(msg, translation_domain=DOMAIN, translation_key="ok_plain")\n',
    "class BaseInit(HomeAssistantError):\n    def __init__(self, msg: str) -> None:\n        HomeAssistantError.__init__(self, msg)\n",
    'class SelfTr(HomeAssistantError):\n    def __init__(self, n: str) -> None:\n        super().__init__(n, translation_domain=DOMAIN, translation_key="name_only", translation_placeholders={"name": n})\nclass Child(SelfTr):\n    pass\ndef u() -> None:\n    raise Child("Gate")\n',
])
def test_probe2_subclass_init_totality_and_passthrough(snippet: str) -> None:
    """Subclass __init__ must self-translate on all paths or forward translation args/**kwargs."""
    assert "FRENCK-EXC-01" in [r for r, _ in _audit_snippet(snippet)]
    valid = 'class KwP(ServiceValidationError):\n    def __init__(self, m: str, **kw: object) -> None:\n        super().__init__(m, **kw)\nclass STr(HomeAssistantError):\n    def __init__(self, n: str) -> None:\n        super().__init__(n, translation_domain=DOMAIN, translation_key="name_only", translation_placeholders={"name": n})\ndef ok() -> None:\n    raise KwP("x", translation_domain=DOMAIN, translation_key="ok_plain")\n    raise STr("Garage")\n'
    assert _audit_snippet(valid) == []


@pytest.mark.parametrize("snippet", [
    "def f() -> None:\n    raise HomeAssistantError\n",
    "def f(c: bool) -> None:\n    raise (HomeAssistantError if c else ServiceValidationError)('msg')\n",
    "def f() -> None:\n    raise Unauthorized('denied')\n",
    "def f() -> None:\n    raise PlatformNotReady('wait')\n",
    "def f() -> None:\n    try:\n        from homeassistant.exceptions import InvalidStateError as ISE\n    except ImportError:\n        pass\n    Alias = ISE\n    class Nested(Alias):\n        pass\n    raise Nested('bad')\n",
    'def f() -> None:\n    raise HomeAssistantError("x", translation_domain=mqtt.DOMAIN, translation_key="ok_plain")\n',
    'def f(GLOBAL_KEY: str) -> None:\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key=GLOBAL_KEY)\n',
])
def test_probe3_bare_raise_conditional_call_hierarchy_and_scoping(snippet: str) -> None:
    """Bare class raise, conditional call exprs, Unauthorized/PlatformNotReady, and scoped aliases fail."""
    assert _audit_snippet(snippet)
    frenck = audit_python_source(f"{COMPONENT_REL}/mod.py", snippet, strings_data={"exceptions": STRINGS})
    assert any(f.rule in {"FRENCK-EXC-01", "FRENCK-EXC-02"} for f in frenck)


def test_cross_module_isolation_locales_and_icon_parity_exclusion(tmp_path: Path) -> None:
    """Cross-module class collisions, missing locale files, and aliased platform exception calls work cleanly."""
    comp, trans, docs = tmp_path / "custom_components" / "myhome", tmp_path / "custom_components" / "myhome" / "translations", tmp_path / "docs" / "configuration"
    trans.mkdir(parents=True)
    docs.mkdir(parents=True)
    payload = {"exceptions": {"name_only": {"message": "{name}: refused"}}, "services": {}, "entity": {}}
    (comp / "strings.json").write_text(json.dumps(payload), encoding="utf-8")
    for loc in REQUIRED_LOCALES:
        (trans / f"{loc}.json").write_text(json.dumps(payload), encoding="utf-8")
    (comp / "icons.json").write_text(json.dumps({"services": {}, "entity": {}}), encoding="utf-8")
    for fn in ("services.yaml", "services.py"):
        (comp / fn).write_text("", encoding="utf-8")
    (docs / "services.md").write_text("", encoding="utf-8")
    (comp / "const.py").write_text('DOMAIN = "myhome"\n', encoding="utf-8")
    (comp / "a_exc.py").write_text("from homeassistant.exceptions import ServiceValidationError\nclass Shared(ServiceValidationError):\n    pass\n", encoding="utf-8")
    (comp / "z_plain.py").write_text("class Shared(Exception):\n    pass\ndef ok() -> None:\n    raise Shared('internal')\n", encoding="utf-8")
    (comp / "cover.py").write_text("from .a_exc import Shared as Denied\nfrom .const import DOMAIN\ndef run() -> None:\n    raise Denied('no', translation_domain=DOMAIN, translation_key='name_only', translation_placeholders={'name': 'Gate'})\n", encoding="utf-8")
    assert check_repo_exceptions(tmp_path)[0] == []
    checker = StandardsChecker()
    check_service_and_icon_parity(checker, root_dir=tmp_path)
    assert checker.errors == []
    (trans / "nl.json").unlink()
    assert any("nl.json" in v.path for v in check_repo_exceptions(tmp_path)[0])
    assert any(f.rule == "FRENCK-EXC-02" and "nl.json" in f.path for f in audit_tree(tmp_path))


def test_runtime_conftest_guard_catches_myhome_violations_and_allows_core(_guard_myhome_exception_translations: list[str]) -> None:
    """Runtime hook catches untranslated/mis-placeholdered myhome exceptions while ignoring HA core/test errors."""
    assert isinstance(Unauthorized(), HomeAssistantError) and isinstance(HomeAssistantError("mock"), HomeAssistantError)
    assert AccessDenied("x", translation_domain=DOMAIN, translation_key="access_nothing_to_cancel", translation_placeholders={"name": "Garage"}).translation_domain == DOMAIN
    assert CalibrationInterrupted("S", "wall").translation_key == "calibration_interrupted"
    assert CalibrationCutoff("S", "close", 60.5, 60.0).translation_key == "calibration_actuator_cutoff_close"
    assert _guard_myhome_exception_translations == []
    for fn, match in (
        (lambda: AccessDenied("untranslated"), "missing valid myhome translation_domain/key"),
        (lambda: AccessDenied("bad", translation_domain=DOMAIN, translation_key="access_nothing_to_cancel", translation_placeholders={"name": 123}), "non-str placeholder values"),  # type: ignore[dict-item]
        (lambda: exec(compile("raise ServiceValidationError('raw')", str(ROOT_DIR / "custom_components" / "myhome" / "_probe.py"), "exec"), {"ServiceValidationError": ServiceValidationError}), "ServiceValidationError missing valid myhome"),
    ):
        with pytest.raises(AssertionError, match=match):
            fn()
        _guard_myhome_exception_translations.clear()
