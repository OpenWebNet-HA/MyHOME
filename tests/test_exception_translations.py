"""Tests for scripts/exception_translation_check.py, validator wiring, and the runtime guard."""
from __future__ import annotations

import ast
import gc
import json
import os
import textwrap
import warnings
from pathlib import Path

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized

import tests.conftest as conftest_mod
from custom_components.myhome.access_policy import AccessDenied
from custom_components.myhome.const import DOMAIN
from custom_components.myhome.cover_calibration import CalibrationCutoff, CalibrationInterrupted
from scripts.exception_translation_check import (
    COMPONENT_REL,
    REQUIRED_LOCALES,
    ExcIndex,
    audit_module_exceptions,
    check_repo_exceptions,
    extract_placeholders,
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
    (comp / "cover.py").write_text(
        "from homeassistant.exceptions import HomeAssistantError\n"
        "from .a_exc import Shared as Denied\n"
        "from .const import DOMAIN\n"
        "class PlatformSelfTr(HomeAssistantError):\n"
        "    def __init__(self, name: str) -> None:\n"
        "        super().__init__(name, translation_domain=DOMAIN, translation_key='name_only', translation_placeholders={'name': name})\n"
        "def run() -> None:\n"
        "    raise Denied('no', translation_domain=DOMAIN, translation_key='name_only', translation_placeholders={'name': 'Gate'})\n"
        "    raise PlatformSelfTr('Gate')\n",
        encoding="utf-8",
    )
    assert check_repo_exceptions(tmp_path)[0] == []
    checker = StandardsChecker()
    check_service_and_icon_parity(checker, root_dir=tmp_path)
    assert checker.errors == []
    (trans / "nl.json").unlink()
    assert any("nl.json" in v.path for v in check_repo_exceptions(tmp_path)[0])
    assert any(f.rule == "FRENCK-EXC-02" and "nl.json" in f.path for f in audit_tree(tmp_path))


def _write_mini_repo(tmp_path: Path, files: dict[str, str], *, strings_exc: dict[str, object] | None = None, locale_overrides: dict[str, dict[str, object]] | None = None) -> None:
    comp, trans = tmp_path / "custom_components" / "myhome", tmp_path / "custom_components" / "myhome" / "translations"
    trans.mkdir(parents=True, exist_ok=True)
    exc_map = STRINGS if strings_exc is None else strings_exc
    (comp / "strings.json").write_text(json.dumps({"exceptions": exc_map}), encoding="utf-8")
    for loc in REQUIRED_LOCALES:
        loc_exc = (locale_overrides or {}).get(loc, exc_map)
        (trans / f"{loc}.json").write_text(json.dumps({"exceptions": loc_exc}), encoding="utf-8")
    (comp / "const.py").write_text('DOMAIN = "myhome"\n', encoding="utf-8")
    for rel, content in files.items():
        p = comp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(content), encoding="utf-8")


def test_cross_module_reexports_and_cycle_guard(tmp_path: Path) -> None:
    """Re-exported custom and built-in HA exceptions are traced across modules without cycle loops."""
    _write_mini_repo(
        tmp_path,
        {
            "a.py": """
                from homeassistant.exceptions import ServiceValidationError
                from .const import DOMAIN
                class MyDenied(ServiceValidationError):
                    pass
                class SelfTr(ServiceValidationError):
                    def __init__(self, name: str) -> None:
                        super().__init__(name, translation_domain=DOMAIN, translation_key="name_only", translation_placeholders={"name": name})
            """,
            "b.py": """
                from homeassistant.exceptions import HomeAssistantError
                from .a import MyDenied, SelfTr
            """,
            "cyc1.py": "from .cyc2 import LoopErr\n",
            "cyc2.py": "from .cyc1 import LoopErr\ndef g() -> None:\n    raise LoopErr('x')\n",
            "mod.py": """
                from .b import HomeAssistantError, MyDenied, SelfTr
                def bad1() -> None:
                    raise MyDenied("raw")
                def bad2() -> None:
                    raise HomeAssistantError("raw")
                def good() -> None:
                    raise SelfTr("Garage")
            """,
        },
    )
    violations = check_repo_exceptions(tmp_path)[0]
    mod_msgs = [v.message for v in violations if v.path.endswith("/mod.py")]
    assert len(mod_msgs) == 2
    assert any("MyDenied" in m for m in mod_msgs)
    assert any("HomeAssistantError" in m for m in mod_msgs)
    assert not any("SelfTr" in m for m in mod_msgs)


def test_package_level_imports_and_domain_alias_spoofing(tmp_path: Path) -> None:
    """Package-root/unaliased imports resolve properly and spoofed DOMAIN aliases fail closed."""
    _write_mini_repo(
        tmp_path,
        {
            "a.py": "from homeassistant.exceptions import ServiceValidationError\nclass MyDenied(ServiceValidationError):\n    pass\n",
            "other.py": 'WRONG = "other"\n',
            "pkg_bad.py": """
                from custom_components.myhome import a
                import custom_components.myhome.a
                def f1() -> None:
                    raise a.MyDenied("raw")
                def f2() -> None:
                    raise custom_components.myhome.a.MyDenied("raw")
            """,
            "pkg_good.py": """
                from custom_components.myhome import const
                import custom_components.myhome.const
                from homeassistant.exceptions import HomeAssistantError
                def f1() -> None:
                    raise HomeAssistantError("x", translation_domain=const.DOMAIN, translation_key="ok_plain")
                def f2() -> None:
                    raise HomeAssistantError("x", translation_domain=custom_components.myhome.const.DOMAIN, translation_key="ok_plain")
                def f3() -> None:
                    from .const import DOMAIN
                    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="ok_plain")
            """,
            "spoof_import.py": """
                import os as DOMAIN
                from homeassistant.exceptions import HomeAssistantError
                def f() -> None:
                    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="ok_plain")
            """,
            "spoof_from.py": """
                from .other import WRONG as DOMAIN
                from homeassistant.exceptions import HomeAssistantError
                def f() -> None:
                    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="ok_plain")
            """,
            "spoof_rebind.py": """
                from .const import DOMAIN
                DOMAIN = "other"
                from homeassistant.exceptions import HomeAssistantError
                def f() -> None:
                    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="ok_plain")
            """,
        },
    )
    violations = check_repo_exceptions(tmp_path)[0]
    by_file = {Path(v.path).name: [x.message for x in violations if x.path == v.path] for v in violations}
    assert len(by_file.get("pkg_bad.py", [])) == 2
    assert "pkg_good.py" not in by_file
    for spoof in ("spoof_import.py", "spoof_from.py", "spoof_rebind.py"):
        assert any("translation_domain" in m for m in by_file.get(spoof, [])), f"{spoof} bypassed DOMAIN check"


@pytest.mark.parametrize("snippet", [
    'def f() -> None:\n    ph = {"host": "1.2.3.4", "reason": "ok"}\n    try:\n        pass\n    except Exception as ph:\n        pass\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="host_err", translation_placeholders=ph)\n',
    'def f(x: object) -> None:\n    ph = {"host": "1.2.3.4", "reason": "ok"}\n    match x:\n        case ph:\n            pass\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="host_err", translation_placeholders=ph)\n',
    'def f(x: object) -> None:\n    ph = {"host": "1.2.3.4", "reason": "ok"}\n    match x:\n        case [*ph]:\n            pass\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="host_err", translation_placeholders=ph)\n',
    'def f(x: object) -> None:\n    ph = {"host": "1.2.3.4", "reason": "ok"}\n    match x:\n        case {**ph}:\n            pass\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="host_err", translation_placeholders=ph)\n',
    'def f() -> None:\n    ph = {"host": "1.2.3.4", "reason": "ok"}\n    def inner() -> None:\n        del ph["host"]\n    inner()\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="host_err", translation_placeholders=ph)\n',
    'def f() -> None:\n    ph = {"host": "1.2.3.4", "reason": "ok"}\n    def inner() -> None:\n        ph["extra"] = "bad"\n    inner()\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="host_err", translation_placeholders=ph)\n',
])
def test_dict_taint_except_match_and_nested_subscript(snippet: str) -> None:
    """ExceptHandler, MatchAs/MatchStar/MatchMapping bindings and nested subscript mutations taint dicts."""
    assert "FRENCK-EXC-02" in [r for r, _ in _audit_snippet(snippet)]


def test_malformed_braces_and_empty_placeholders_fail_closed(tmp_path: Path) -> None:
    """Malformed format strings and empty/positional placeholders fail closed with FRENCK-EXC-02."""
    for bad_msg, pat in (
        ("{name} {unclosed", r"expected '\}'|Single '\{'"),
        ("{name} }", r"Single '\}'"),
        ("{name} {}", r"Empty, positional, or invalid placeholder"),
        ("{name} {0}", r"Empty, positional, or invalid placeholder"),
        ("{name} {bad-ident}", r"Empty, positional, or invalid placeholder"),
        ("{name} {a b}", r"Empty, positional, or invalid placeholder"),
    ):
        with pytest.raises(ValueError, match=pat):
            extract_placeholders(bad_msg)

    res = audit_python_source(
        f"{COMPONENT_REL}/mod.py",
        'from .const import DOMAIN\ndef f() -> None:\n    raise HomeAssistantError("x", translation_domain=DOMAIN, translation_key="bad_tpl", translation_placeholders={"name": "A"})\n',
        strings_data={"exceptions": {"bad_tpl": {"message": "{name} {unclosed"}}},
    )
    assert any(f.rule == "FRENCK-EXC-02" and "malformed" in f.message for f in res)

    _write_mini_repo(
        tmp_path,
        {"mod.py": "from .const import DOMAIN\n"},
        strings_exc={"name_only": {"message": "{name}: refused"}},
        locale_overrides={
            "fr": {"name_only": {"message": "{name} {unclosed"}},
            "it": {"name_only": {"message": "{name} }"}},
            "nl": {"name_only": {"message": "{name} {}"}},
        },
    )
    violations = check_repo_exceptions(tmp_path)[0]
    for loc in ("fr.json", "it.json", "nl.json"):
        assert any(v.frenck_rule == "FRENCK-EXC-02" and v.path.endswith(loc) for v in violations)

    _write_mini_repo(
        tmp_path,
        {"mod.py": "from .const import DOMAIN\n"},
        strings_exc={"name_only": {"message": "{name} {}"}},
    )
    st_violations = check_repo_exceptions(tmp_path)[0]
    assert any(v.frenck_rule == "FRENCK-EXC-02" and v.path.endswith("strings.json") for v in st_violations)
    assert not any("Orphaned" in v.message for v in st_violations)


def test_class_legb_and_non_call_raise_precision() -> None:
    """Subclass __init__ skips class scope per LEGB and non-Call raise ignores isinstance() tests."""
    legb_ok = """
        from .const import DOMAIN
        class CustomErr(HomeAssistantError):
            DOMAIN = "other"
            def __init__(self, msg: str) -> None:
                super().__init__(msg, translation_domain=DOMAIN, translation_key="ok_plain")
    """
    assert _audit_snippet(legb_ok) == []

    isinstance_ok = """
        from .const import DOMAIN
        def f(err: Exception, flag: bool) -> None:
            raise (err if isinstance(err, HomeAssistantError) else ValueError("bad"))
        def g(x: object) -> None:
            raise (ValueError if isinstance(x, HomeAssistantError) else TypeError)("bad")
        def h(flag: bool) -> None:
            raise (HomeAssistantError("x", translation_domain=DOMAIN, translation_key="ok_plain") if flag else ValueError("bad"))
    """
    assert _audit_snippet(isinstance_ok) == []

    bare_ifexp = """
        def f(flag: bool) -> None:
            raise (HomeAssistantError if flag else ValueError("bad"))
    """
    assert "FRENCK-EXC-01" in [r for r, _ in _audit_snippet(bare_ifexp)]


def test_audit_hardening_alpha_rebind_passthrough_dup_class_walrus_super_and_subpkg(tmp_path: Path) -> None:
    """Alphabetical rebinds, passthrough clobbers, duplicate ClassDefs, walrus/super rebinds, and subpackages fail closed."""
    _write_mini_repo(
        tmp_path,
        {
            "b.py": """
                from .z import MyDenied
                if False:
                    MyDenied = ValueError
                def f() -> None:
                    raise MyDenied("raw")
            """,
            "z.py": """
                from homeassistant.exceptions import ServiceValidationError
                class MyDenied(ServiceValidationError):
                    pass
            """,
            "core/__init__.py": """
                from homeassistant.exceptions import ServiceValidationError
                class CoreErr(ServiceValidationError):
                    pass
            """,
            "core/sub.py": """
                from homeassistant.exceptions import ServiceValidationError
                class SubErr(ServiceValidationError):
                    pass
            """,
            "subpkg_caller.py": """
                from custom_components.myhome.core import CoreErr, sub
                from .core import sub as rel_sub
                def f1() -> None:
                    raise CoreErr("raw")
                def f2() -> None:
                    raise sub.SubErr("raw")
                def f3() -> None:
                    raise rel_sub.SubErr("raw")
            """,
            "edge_cases.py": """
                from homeassistant.exceptions import HomeAssistantError
                from .const import DOMAIN
                def walrus_case() -> None:
                    (E := HomeAssistantError)
                    raise E("raw")
                class ReboundSuper(HomeAssistantError):
                    def __init__(self, msg: str) -> None:
                        super = lambda: object()
                        super().__init__(msg, translation_domain=DOMAIN, translation_key="ok_plain")
                class KwOverride(HomeAssistantError):
                    def __init__(self, msg: str, **kw: object) -> None:
                        super().__init__(msg, **kw, translation_domain="wrong")
                class PartialExplicit(HomeAssistantError):
                    def __init__(self, msg: str, *, translation_domain: str, translation_key: str) -> None:
                        super().__init__(msg, translation_domain=translation_domain, translation_key=translation_key, translation_placeholders={"bogus": "1"})
                if True:
                    class DupErr(HomeAssistantError):
                        def __init__(self, msg: str) -> None:
                            HomeAssistantError.__init__(self, msg)
                else:
                    class DupErr(Exception):
                        pass
                def call_dup() -> None:
                    raise DupErr("raw")
            """,
        },
    )
    violations = check_repo_exceptions(tmp_path)[0]
    by_file: dict[str, list[str]] = {}
    for v in violations:
        by_file.setdefault(Path(v.path).name, []).append(v.message)
    assert any("MyDenied" in m for m in by_file.get("b.py", []))
    assert len(by_file.get("subpkg_caller.py", [])) == 3
    edge_msgs = by_file.get("edge_cases.py", [])
    assert any("E must specify" in m for m in edge_msgs)
    assert any("ReboundSuper.__init__" in m for m in edge_msgs)
    assert any("KwOverride.__init__" in m for m in edge_msgs)
    assert any("PartialExplicit.__init__" in m for m in edge_msgs)
    assert any("DupErr.__init__" in m for m in edge_msgs)
    assert any("DupErr must specify" in m for m in edge_msgs)


def test_runtime_conftest_guard_catches_myhome_violations_and_allows_core(_guard_myhome_exception_translations: list[str]) -> None:
    """Runtime hook catches untranslated/mis-placeholdered myhome exceptions while ignoring HA core/test errors."""
    assert conftest_mod._MYHOME_CC_DIR == os.path.normcase(os.path.realpath(str(ROOT_DIR / "custom_components" / "myhome")) + os.sep)
    ForeignPrefixErr = type("ForeignPrefixErr", (HomeAssistantError,), {"__module__": "custom_components.myhome_other"})
    ExactPkgErr = type("ExactPkgErr", (HomeAssistantError,), {"__module__": "custom_components.myhome"})
    assert isinstance(ForeignPrefixErr("foreign"), HomeAssistantError)
    assert isinstance(Unauthorized(), HomeAssistantError) and isinstance(HomeAssistantError("mock"), HomeAssistantError)
    assert AccessDenied("x", translation_domain=DOMAIN, translation_key="access_nothing_to_cancel", translation_placeholders={"name": "Garage"}).translation_domain == DOMAIN
    assert CalibrationInterrupted("S", "wall").translation_key == "calibration_interrupted"
    assert CalibrationCutoff("S", "close", 60.5, 60.0).translation_key == "calibration_actuator_cutoff_close"
    assert _guard_myhome_exception_translations == []

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        assert conftest_mod._load_exc_slots()
        gc.collect()
    assert not [w for w in caught if issubclass(w.category, ResourceWarning)]

    for fn, match in (
        (lambda: ExactPkgErr("untranslated"), "ExactPkgErr missing valid myhome translation_domain/key"),
        (lambda: AccessDenied("untranslated"), "missing valid myhome translation_domain/key"),
        (lambda: AccessDenied("bad", translation_domain=DOMAIN, translation_key="access_nothing_to_cancel", translation_placeholders={"name": 123}), "non-str placeholder values"),  # type: ignore[dict-item]
        (lambda: exec(compile("raise ServiceValidationError('raw')", str(ROOT_DIR / "custom_components" / "myhome" / "_probe.py"), "exec"), {"ServiceValidationError": ServiceValidationError}), "ServiceValidationError missing valid myhome"),
    ):
        with pytest.raises(AssertionError, match=match):
            fn()
        _guard_myhome_exception_translations.clear()


def _audit_notification_localization(root_dir: Path = ROOT_DIR) -> list[str]:
    """Audit common notification key/locale parity, AccessExecutionAborted/cancel calls, and raw notify calls."""
    comp_dir = root_dir / COMPONENT_REL
    common_raw = json.loads((comp_dir / "strings.json").read_text(encoding="utf-8")).get("common", {})
    common: dict[str, str] = common_raw if isinstance(common_raw, dict) else {}
    access_common = {k: v for k, v in common.items() if k.startswith("access_notify_")}
    referenced: set[str] = set()
    errors: list[str] = []
    if not isinstance(common_raw, dict):
        errors.append("strings.json['common'] is not a mapping")
    for key, tmpl in sorted(common.items()):
        if not isinstance(tmpl, str) or not tmpl.strip():
            errors.append(f"strings.json['common'][{key!r}] missing or empty")
    for locale in REQUIRED_LOCALES:
        loc_path = comp_dir / "translations" / f"{locale}.json"
        if not loc_path.is_file():
            errors.append(f"translations/{locale}.json is missing")
            continue
        loc_common = json.loads(loc_path.read_text(encoding="utf-8")).get("common")
        if not isinstance(loc_common, dict):
            errors.append(f"translations/{locale}.json missing top-level 'common' mapping")
            continue
        for key, tmpl in sorted(common.items()):
            loc_val = loc_common.get(key)
            if not isinstance(loc_val, str) or not loc_val.strip():
                errors.append(f"translations/{locale}.json['common'][{key!r}] missing or empty")
            elif isinstance(tmpl, str) and (got := extract_placeholders(loc_val)) != (expected := extract_placeholders(tmpl)):
                errors.append(
                    f"translations/{locale}.json['common'][{key!r}] placeholders {sorted(got)} != {sorted(expected)}"
                )
        if extra := sorted(set(loc_common) - set(common)):
            errors.append(f"translations/{locale}.json['common'] has keys not in strings.json: {extra}")
    for path in sorted(comp_dir.rglob("*.py")):
        rel = path.relative_to(root_dir).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=rel)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("access_notify_"):
                referenced.add(node.value)
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if (isinstance(fn, ast.Name) and fn.id == "AccessExecutionAborted") or (isinstance(fn, ast.Attribute) and fn.attr == "AccessExecutionAborted"):
                kws = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None}
                rk, ph = kws.get("reason_key"), kws.get("placeholders")
                if any(kw.arg is None for kw in node.keywords) or not (isinstance(rk, ast.Constant) and isinstance(rk.value, str) and rk.value in common):
                    errors.append(f"{rel}:{node.lineno}: AccessExecutionAborted missing literal common reason_key")
                    continue
                if ph is None or (isinstance(ph, ast.Constant) and ph.value is None):
                    ph_keys: set[str] | None = set()
                elif isinstance(ph, ast.Dict) and all(isinstance(k, ast.Constant) and isinstance(k.value, str) for k in ph.keys):
                    ph_keys = {k.value for k in ph.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
                else:
                    ph_keys = None
                if ph_keys != (expected_ph := extract_placeholders(common[rk.value])):
                    errors.append(f"{rel}:{node.lineno}: AccessExecutionAborted({rk.value!r}) placeholders {ph_keys} != {expected_ph}")
            elif isinstance(fn, ast.Attribute) and fn.attr == "cancel":
                recv = fn.value
                is_access_cancel = (
                    (rel == f"{COMPONENT_REL}/access_policy.py" and isinstance(recv, ast.Name) and recv.id == "self")
                    or (isinstance(recv, ast.Name) and "access" in recv.id.lower())
                    or (isinstance(recv, ast.Attribute) and "access" in recv.attr.lower())
                    or bool(node.args)
                    or any(kw.arg in {"reason", "reason_key"} for kw in node.keywords)
                )
                if is_access_cancel:
                    kws = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None}
                    rk = kws.get("reason_key")
                    if any(kw.arg is None for kw in node.keywords) or not (isinstance(rk, ast.Constant) and isinstance(rk.value, str) and rk.value in common):
                        errors.append(f"{rel}:{node.lineno}: AccessController.cancel missing literal common reason_key")
                    elif expected_ph := extract_placeholders(common[rk.value]):
                        errors.append(f"{rel}:{node.lineno}: AccessController.cancel({rk.value!r}) expects placeholders {sorted(expected_ph)}")
            elif isinstance(fn, ast.Attribute) and fn.attr == "async_call" and ((isinstance(fn.value, ast.Attribute) and fn.value.attr == "services") or (isinstance(fn.value, ast.Name) and fn.value.id == "services")):
                dom = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "domain"), None)
                if isinstance(dom, ast.Constant) and dom.value in {"notify", "persistent_notification"}:
                    errors.append(f"{rel}:{node.lineno}: raw services.async_call({dom.value!r}, ...) outside localized _notify")
            elif isinstance(fn, ast.Attribute) and fn.attr == "async_create" and isinstance(fn.value, ast.Name) and fn.value.id == "persistent_notification":
                errors.append(f"{rel}:{node.lineno}: raw persistent_notification.async_create(...) call")
    if missing := sorted(referenced - set(access_common)):
        errors.append(f"access_notify_* literals missing from strings.json['common']: {missing}")
    if orphaned := sorted(set(access_common) - referenced):
        errors.append(f"orphaned access_notify_* keys in strings.json['common']: {orphaned}")
    return errors


def test_notification_localization_parity_and_surface() -> None:
    """Common notification keys, locale placeholders, cancel/abort calls, and notify surfaces stay localized."""
    assert _audit_notification_localization(ROOT_DIR) == []


def test_notification_localization_audit_guards(tmp_path: Path) -> None:
    """Notification audit enforces per-locale common placeholders, cancel() reason_key, and scoped orphan checks."""
    comp = tmp_path / "custom_components" / "myhome"
    trans = comp / "translations"
    trans.mkdir(parents=True)
    common = {
        "access_notify_cancel_reason_stop": "stop requested",
        "access_notify_executed": "{name}: {action}",
        "other_feature_label": "Shared {value}",
    }
    (comp / "strings.json").write_text(json.dumps({"common": common}), encoding="utf-8")
    for loc in REQUIRED_LOCALES:
        (trans / f"{loc}.json").write_text(json.dumps({"common": dict(common)}), encoding="utf-8")
    (comp / "access_policy.py").write_text(
        textwrap.dedent("""
            def ok(self, task):
                task.cancel()
                self.cancel("stop requested", reason_key="access_notify_cancel_reason_stop")
                return "access_notify_executed"
        """),
        encoding="utf-8",
    )
    # Non-access_notify_ common keys are allowed without triggering orphan errors
    assert _audit_notification_localization(tmp_path) == []

    # Per-locale placeholder mismatch and extra key in translations/fr.json are caught
    fr_common = dict(common)
    fr_common["access_notify_executed"] = "{name}: {wrong}"
    fr_common["stray_key"] = "extra"
    (trans / "fr.json").write_text(json.dumps({"common": fr_common}), encoding="utf-8")
    errs = _audit_notification_localization(tmp_path)
    assert any("translations/fr.json['common']['access_notify_executed'] placeholders" in e for e in errs)
    assert any("translations/fr.json['common'] has keys not in strings.json: ['stray_key']" in e for e in errs)
    (trans / "fr.json").write_text(json.dumps({"common": dict(common)}), encoding="utf-8")

    # Orphaned access_notify_* key is caught
    common_with_orphan = {**common, "access_notify_unused": "unused"}
    (comp / "strings.json").write_text(json.dumps({"common": common_with_orphan}), encoding="utf-8")
    for loc in REQUIRED_LOCALES:
        (trans / f"{loc}.json").write_text(json.dumps({"common": dict(common_with_orphan)}), encoding="utf-8")
    assert any("orphaned access_notify_* keys" in e and "access_notify_unused" in e for e in _audit_notification_localization(tmp_path))
    (comp / "strings.json").write_text(json.dumps({"common": common}), encoding="utf-8")
    for loc in REQUIRED_LOCALES:
        (trans / f"{loc}.json").write_text(json.dumps({"common": dict(common)}), encoding="utf-8")

    # Missing, unknown, or placeholdered cancel() reason_key is caught
    (comp / "cover.py").write_text(
        textwrap.dedent("""
            def bad(self):
                self._access.cancel("wall button")
                self._access.cancel("bad", reason_key="access_notify_executed")
        """),
        encoding="utf-8",
    )
    errs = _audit_notification_localization(tmp_path)
    assert any("AccessController.cancel missing literal common reason_key" in e for e in errs)
    assert any("AccessController.cancel('access_notify_executed') expects placeholders" in e for e in errs)
