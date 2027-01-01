"""Shared fail-closed AST and locale checker for Home Assistant exception translations."""
from __future__ import annotations

import ast
import json
import string
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Final

COMPONENT_REL: Final = "custom_components/myhome"
CONST_REL: Final = f"{COMPONENT_REL}/const.py"
REQUIRED_LOCALES: Final = ("en", "fr", "it", "nl")
HA_BUILTIN_EXCEPTIONS: Final = frozenset({
    "HomeAssistantError", "ServiceValidationError", "ConfigEntryNotReady", "ConfigEntryAuthFailed",
    "ConfigEntryError", "PlatformNotReady", "Unauthorized", "InvalidStateError",
    "IntegrationError", "NoEntitySpecifiedError", "TemplateError",
})
_MUT_METHODS: Final = frozenset({"update", "setdefault", "pop", "popitem", "clear"})
_TRN_PARAMS: Final = frozenset({"translation_domain", "translation_key", "translation_placeholders"})
ClassKey = tuple[str, str]

@dataclass(frozen=True, slots=True)
class ExcViolation:
    path: str; line: int; message: str; frenck_rule: str = "FRENCK-EXC-01"; severity: str = "error"  # noqa: E702

@dataclass(slots=True)
class _Env:
    classes: dict[str, ClassKey] = field(default_factory=dict); mods: dict[str, str] = field(default_factory=dict)  # noqa: E702
    consts: dict[str, tuple[str, str]] = field(default_factory=dict); bound: set[str] = field(default_factory=set)  # noqa: E702

@dataclass(slots=True)
class ModuleAuditResult:
    violations: list[ExcViolation] = field(default_factory=list); exc_call_ids: set[int] = field(default_factory=set); exc_raise_labels: dict[int, str] = field(default_factory=dict)  # noqa: E702

@dataclass(slots=True)
class ExcIndex:
    classes: dict[ClassKey, list[ast.ClassDef]] = field(default_factory=dict); class_envs: dict[ClassKey, tuple[_Env, ...]] = field(default_factory=dict)  # noqa: E702
    file_envs: dict[str, _Env] = field(default_factory=dict); file_str_consts: dict[str, dict[str, str]] = field(default_factory=dict)  # noqa: E702

    def merge(self, other: ExcIndex) -> None:
        for k, defs in other.classes.items():
            self.classes[k] = list(defs)
        for attr in ("class_envs", "file_envs", "file_str_consts"):
            getattr(self, attr).update(getattr(other, attr))

    def _file_env(self, mod: str) -> _Env | None:
        if (env := self.file_envs.get(mod)) is not None:
            return env
        return self.file_envs.get(f"{mod[:-3]}/__init__.py") if mod.endswith(".py") else None

    def _canonical_key(self, key: ClassKey) -> ClassKey | None:
        seen: set[ClassKey] = set()
        cur: ClassKey | None = key
        while cur is not None:
            if cur[0] == "builtin" or cur in self.classes:
                return cur
            if cur[0].endswith(".py") and (pkg_key := (f"{cur[0][:-3]}/__init__.py", cur[1])) in self.classes:
                return pkg_key
            if cur in seen:
                return None
            seen.add(cur)
            env = self._file_env(cur[0])
            cur = env.classes.get(cur[1]) if env is not None else None
        return None

    def is_ha_exception(self, key: ClassKey, _seen: set[ClassKey] | None = None) -> bool:
        canon = self._canonical_key(key)
        if canon is None:
            return False
        if canon[0] == "builtin":
            return canon[1] in HA_BUILTIN_EXCEPTIONS
        seen = set() if _seen is None else _seen
        if canon in seen or canon not in self.classes:
            return False
        seen.add(canon)
        envs = self.class_envs.get(canon, ())
        return any((bk := _resolve_cls(b, envs, self)) is not None and self.is_ha_exception(bk, seen) for cls_def in self.classes[canon] for b in cls_def.bases)

    def is_self_translating(self, key: ClassKey) -> bool:
        canon = self._canonical_key(key)
        return canon is not None and canon[0] != "builtin" and self.is_ha_exception(canon) and bool(self.classes.get(canon)) and all(_inspect_init(canon, self, cd)[0] for cd in self.classes[canon])

def extract_placeholders(message: str) -> set[str]:
    slots: set[str] = set()
    for _, fn, spec, conv in string.Formatter().parse(message):
        if fn is None:
            continue
        if conv not in (None, "s", "r", "a"):
            raise ValueError(f"Invalid format conversion '!{conv}' in placeholder '{{{fn}}}'")
        root = fn.split(".", 1)[0].split("[", 1)[0]
        if not root or not root.isidentifier():
            raise ValueError(f"Empty, positional, or invalid placeholder '{{{fn}}}' is not allowed")
        slots.add(root)
        if spec:
            slots.update(extract_placeholders(spec))
    return slots

def _params(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, ...]:
    return tuple([*(a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)), *([fn.args.vararg.arg] if fn.args.vararg else []), *([fn.args.kwarg.arg] if fn.args.kwarg else [])])

def _kw(call: ast.Call, name: str) -> ast.expr | None:
    return next((kw.value for kw in reversed(call.keywords) if kw.arg == name), None)

def _scope_stmts(stmts: Sequence[ast.stmt]) -> Iterator[ast.stmt]:
    for st in stmts:
        yield st
        if not isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for sub in (*(getattr(st, a, None) for a in ("body", "orelse", "finalbody")), *(h.body for h in (st.handlers if isinstance(st, (ast.Try, ast.TryStar)) else ())), *(c.body for c in (st.cases if isinstance(st, ast.Match) else ()))):
                if isinstance(sub, list):
                    yield from _scope_stmts(sub)

def _scope_nodes(stmts: Sequence[ast.stmt]) -> Iterator[tuple[ast.AST, bool]]:
    def _w(n: ast.AST, nest: bool) -> Iterator[tuple[ast.AST, bool]]:
        is_def = isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda))
        if not is_def:
            yield n, nest
        for ch in ast.iter_child_nodes(n):
            yield from _w(ch, True if is_def else nest)
    for st in stmts:
        yield from _w(st, False)

def _dotted(expr: ast.expr) -> tuple[str, ...] | None:
    parts: list[str] = []
    cur: ast.expr = expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    return (cur.id, *reversed(parts)) if isinstance(cur, ast.Name) else None

def _resolve_mod(expr: ast.expr, envs: Sequence[_Env]) -> str | None:
    parts = _dotted(expr)
    if not parts:
        return None
    full, root = ".".join(parts), parts[0]
    for ev in reversed(envs):
        if full in ev.mods:
            return ev.mods[full]
        if root in ev.bound and (len(parts) == 1 or not any(m.startswith(f"{root}.") for m in ev.mods)):
            return None
    return "homeassistant.exceptions" if full == "homeassistant.exceptions" else None

def _resolve_cls(expr: ast.expr, envs: Sequence[_Env], idx: ExcIndex) -> ClassKey | None:
    if isinstance(expr, ast.Name):
        for ev in reversed(envs):
            if expr.id in ev.classes or expr.id in ev.bound:
                return ev.classes.get(expr.id)
        return ("builtin", expr.id) if expr.id in HA_BUILTIN_EXCEPTIONS else None
    if isinstance(expr, ast.Attribute) and (mod := _resolve_mod(expr.value, envs)) is not None:
        if mod == "homeassistant.exceptions":
            return ("builtin", expr.attr) if expr.attr in HA_BUILTIN_EXCEPTIONS else None
        return env.classes.get(expr.attr) if (env := idx._file_env(mod)) is not None else (mod, expr.attr)
    return None

def _scan_env(stmts: Sequence[ast.stmt], rel_path: str, pref: str, parents: tuple[_Env, ...], idx: ExcIndex, params: Sequence[str] = (), *, reg: bool = False, is_cls: bool = False) -> _Env:
    ev, aliases, bind_c, top_v, is_top = _Env(bound=set(params)), [], defaultdict(int, {p: 1 for p in params}), {}, reg and not parents
    chain = (*parents, ev)
    for n, nest in _scope_nodes(stmts):
        if not nest and isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            ev.bound.add(n.id); bind_c[n.id] += 1  # noqa: E702
        elif not nest and isinstance(n, ast.NamedExpr):
            aliases.append((n.target.id, n.value))
        elif not nest and isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name:
            ev.bound.add(n.name); bind_c[n.name] += 1  # noqa: E702
        elif not nest and isinstance(n, ast.MatchMapping) and n.rest:
            ev.bound.add(n.rest); bind_c[n.rest] += 1  # noqa: E702
    for st in _scope_stmts(stmts):
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
            ev.bound.add(st.name); bind_c[st.name] += 1  # noqa: E702
            if reg:
                _scan_env(st.body, rel_path, f"{pref}{st.name}.", parents if is_cls else chain, idx, _params(st), reg=True)
        elif isinstance(st, ast.ClassDef):
            key = (rel_path, f"{pref}{st.name}"); ev.classes[st.name] = key; ev.bound.add(st.name); bind_c[st.name] += 1  # noqa: E702
            if reg:
                idx.classes.setdefault(key, []).append(st)
                idx.class_envs.setdefault(key, chain)
                _scan_env(st.body, rel_path, f"{pref}{st.name}.", chain, idx, reg=True, is_cls=True)
        elif isinstance(st, ast.Import):
            for al in st.names:
                loc = al.asname or al.name.split(".", 1)[0]
                ev.bound.add(loc)
                if al.asname or "." not in al.name:
                    bind_c[loc] += 1
                if al.name == "homeassistant.exceptions":
                    ev.mods[al.asname or al.name] = "homeassistant.exceptions"
                elif al.name.startswith("custom_components.myhome."):
                    ev.mods[al.asname or al.name] = al.name.replace(".", "/") + ".py"
        elif isinstance(st, ast.ImportFrom):
            parts = PurePosixPath(rel_path).parts[:-st.level] if st.level else ()
            pkg_root = st.level == 0 and st.module == "custom_components.myhome"
            tmod = (st.module if st.module == "homeassistant.exceptions" else (st.module.replace(".", "/") + ".py" if st.module and st.module.startswith("custom_components.myhome.") else None)) if st.level == 0 else (("/".join((*parts, *st.module.split("."))) + ".py" if st.module else "/".join(parts)) if parts else None)
            for al in st.names:
                if al.name == "*":
                    if tmod != CONST_REL:
                        ev.bound.add("DOMAIN"); bind_c["DOMAIN"] += 1  # noqa: E702
                    continue
                loc = al.asname or al.name; ev.bound.add(loc); bind_c[loc] += 1  # noqa: E702
                if st.level == 0 and st.module == "homeassistant" and al.name == "exceptions":
                    ev.mods[loc] = "homeassistant.exceptions"
                elif tmod == "homeassistant.exceptions" and al.name in HA_BUILTIN_EXCEPTIONS:
                    ev.classes[loc] = ("builtin", al.name)
                elif pkg_root:
                    ev.mods[loc] = f"{COMPONENT_REL}/{al.name}.py"
                    ev.classes[loc] = ev.consts[loc] = (f"{COMPONENT_REL}/__init__.py", al.name)
                elif st.module is None and tmod:
                    ev.mods[loc] = f"{tmod}/{al.name}.py"
                    ev.classes[loc] = ev.consts[loc] = (f"{tmod}/__init__.py", al.name)
                elif tmod:
                    ev.classes[loc] = ev.consts[loc] = (tmod, al.name)
                    if tmod.endswith(".py"):
                        ev.mods[loc] = f"{tmod[:-3]}/{al.name}.py"
        elif isinstance(st, (ast.Assign, ast.AnnAssign)) and st.value is not None:
            tgts = st.targets if isinstance(st, ast.Assign) else [st.target]
            for t in (x for x in tgts if isinstance(x, ast.Name)):
                aliases.append((t.id, st.value))
                if is_top and len(tgts) == 1 and isinstance(st.value, ast.Constant) and isinstance(st.value.value, str):
                    top_v[t.id] = st.value.value
        elif isinstance(st, ast.AugAssign) and isinstance(st.target, ast.Name):
            bind_c[st.target.id] += 1
    for k in [k for k in ev.consts if bind_c[k] > 1]:
        ev.consts.pop(k, None)
    for k in [k for k, v in ev.mods.items() if v == CONST_REL and bind_c[k.split(".", 1)[0]] > (1 if "." not in k else 0)]:
        ev.mods.pop(k, None)
    if is_top:
        idx.file_str_consts[rel_path] = {k: v for k, v in top_v.items() if bind_c[k] == 1}
    for nm, val in aliases:
        if (rk := _resolve_cls(val, chain, idx)) is not None:
            ev.classes[nm] = rk
    return ev

def index_module(rel_path: str, tree: ast.Module, idx: ExcIndex) -> None:
    for k in [k for k in idx.classes if k[0] == rel_path]:
        idx.classes.pop(k, None)
        idx.class_envs.pop(k, None)
    idx.file_envs[rel_path] = _scan_env(tree.body, rel_path, "", (), idx, reg=True)

def _all_paths_super(stmts: Sequence[ast.stmt], super_ids: set[int]) -> bool:
    for st in stmts:
        if (isinstance(st, ast.Expr) and id(st.value) in super_ids) or isinstance(st, ast.Raise) or (isinstance(st, ast.If) and _all_paths_super(st.body, super_ids) and _all_paths_super(st.orelse, super_ids)):
            return True
        if isinstance(st, ast.Return) or any(isinstance(n, ast.Return) and not nest for n, nest in _scope_nodes([st])):
            return False
    return False

def _dict_keys(expr: ast.expr, envs: Sequence[_Env]) -> set[str] | None:
    if isinstance(expr, ast.Dict):
        keys = [k.value for k in expr.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]
        return set(keys) if len(keys) == len(expr.keys) else None
    return {kw.arg for kw in expr.keywords if kw.arg} if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "dict" and not any("dict" in e.bound for e in envs) and not expr.args and all(kw.arg is not None for kw in expr.keywords) else None

def _analyze_dicts(stmts: Sequence[ast.stmt], params: Sequence[str], envs: Sequence[_Env]) -> tuple[dict[str, set[str]], set[str]]:
    counts, tainted, raw = defaultdict(int, {p: 1 for p in params}), set(), {}
    for st in _scope_stmts(stmts):
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            tainted.add(st.name)
    for n, nest in _scope_nodes(stmts):
        if isinstance(n, (ast.Global, ast.Nonlocal)):
            tainted.update(n.names)
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in _MUT_METHODS and isinstance(n.func.value, ast.Name):
            tainted.add(n.func.value.id)
        elif isinstance(n, ast.Subscript) and isinstance(n.ctx, (ast.Store, ast.Del)) and isinstance(n.value, ast.Name):
            tainted.add(n.value.id)
        elif not nest and isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            counts[n.id] += 1
        elif not nest and isinstance(n, (ast.AugAssign, ast.NamedExpr)) and isinstance(n.target, ast.Name):
            tainted.add(n.target.id)
        elif not nest and isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name:
            tainted.add(n.name)
        elif not nest and isinstance(n, ast.MatchMapping) and n.rest:
            tainted.add(n.rest)
        elif not nest and isinstance(n, (ast.Import, ast.ImportFrom)):
            tainted.update(a.asname or a.name.split(".", 1)[0] for a in n.names if a.name != "*")
        elif not nest and isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None:
            tgts = n.targets if isinstance(n, ast.Assign) else [n.target]
            if len(tgts) == 1 and isinstance(tgts[0], ast.Name):
                raw[tgts[0].id] = n.value
    bad = tainted | {k for k, c in counts.items() if c > 1}
    return {nm: ks for nm, ex in raw.items() if counts[nm] == 1 and nm not in bad and (ks := _dict_keys(ex, envs)) is not None}, bad

def _is_const_domain(key: ClassKey, idx: ExcIndex) -> bool:
    seen: set[ClassKey] = set()
    cur: ClassKey | None = key
    while cur is not None:
        if cur == (CONST_REL, "DOMAIN"):
            return True
        if cur in seen:
            return False
        seen.add(cur)
        env = idx._file_env(cur[0])
        cur = env.consts.get(cur[1]) if env is not None else None
    return False

def _valid_domain(expr: ast.expr, rel_path: str, envs: Sequence[_Env], idx: ExcIndex) -> bool:
    if isinstance(expr, ast.Constant) and expr.value == "myhome":
        return True
    if isinstance(expr, ast.Name) and expr.id == "DOMAIN":
        for i in range(len(envs) - 1, -1, -1):
            e = envs[i]
            if "DOMAIN" in e.consts or "DOMAIN" in e.bound:
                if (c := e.consts.get("DOMAIN")) is not None:
                    return _is_const_domain(c, idx)
                return i == 0 and idx.file_str_consts.get(rel_path, {}).get("DOMAIN") == "myhome"
        return True
    if isinstance(expr, ast.Attribute) and expr.attr == "DOMAIN":
        mod = _resolve_mod(expr.value, envs)
        return mod is not None and _is_const_domain((mod, "DOMAIN"), idx)
    return False

def _resolve_keys(expr: ast.expr | None, rel_path: str, envs: Sequence[_Env], idx: ExcIndex) -> list[str] | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return [expr.value]
    if isinstance(expr, ast.Name):
        for e in reversed(envs[1:]):
            if expr.id in e.consts or expr.id in e.bound:
                return [v] if expr.id in e.consts and (v := idx.file_str_consts.get(e.consts[expr.id][0], {}).get(e.consts[expr.id][1])) is not None else None
        if (v := idx.file_str_consts.get(rel_path, {}).get(expr.id)) is not None:
            return [v]
        if envs and expr.id in envs[0].consts and (v := idx.file_str_consts.get(envs[0].consts[expr.id][0], {}).get(envs[0].consts[expr.id][1])) is not None:
            return [v]
        return [v] if expr.id not in (envs[0].bound if envs else set()) and (v := idx.file_str_consts.get(CONST_REL, {}).get(expr.id)) is not None else None
    if isinstance(expr, ast.IfExp):
        lk, rk = _resolve_keys(expr.body, rel_path, envs, idx), _resolve_keys(expr.orelse, rel_path, envs, idx)
        return [*lk, *rk] if lk is not None and rk is not None else None
    return None

def _resolve_ph(ph: ast.expr | None, safe_dicts: Mapping[str, set[str]], envs: Sequence[_Env]) -> set[str] | None:
    return set() if ph is None or (isinstance(ph, ast.Constant) and ph.value is None) else (d if (d := _dict_keys(ph, envs)) is not None else (safe_dicts.get(ph.id) if isinstance(ph, ast.Name) else None))

def _inspect_init(key: ClassKey, idx: ExcIndex, cls_def: ast.ClassDef | None = None) -> tuple[bool, bool, list[ast.Call], list[ast.Call], ast.FunctionDef | None]:
    target = cls_def if cls_def is not None else (idx.classes[key][0] if idx.classes.get(key) else None)
    init_fn = next((n for n in (target.body if target else ()) if isinstance(n, ast.FunctionDef) and n.name == "__init__"), None)
    if init_fn is None:
        return False, True, [], [], None
    pn = _params(init_fn)
    base_e = idx.class_envs.get(key, ())
    init_ev = _scan_env(init_fn.body, key[0], f"{key[1]}.__init__.", base_e, idx, pn)
    envs, shad = (*base_e, init_ev), "super" in init_ev.bound
    inits = [n for n, nest in _scope_nodes(init_fn.body) if not nest and isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "__init__"]
    supers = [c for c in inits if not shad and isinstance(c.func, ast.Attribute) and isinstance(c.func.value, ast.Call) and isinstance(c.func.value.func, ast.Name) and c.func.value.func.id == "super"]
    bad = [c for c in inits if c not in supers]
    all_sup = not bad and bool(supers) and _all_paths_super(init_fn.body, {id(c) for c in supers})
    safe_d, bad_v = _analyze_dicts(init_fn.body, pn, envs)
    exp, kw = (set(pn) - {"self"}) & _TRN_PARAMS, (init_fn.args.kwarg.arg if init_fn.args.kwarg else None)
    is_pass = all_sup and not (exp & bad_v) and not (kw and kw in bad_v) and (kw is not None or _TRN_PARAMS <= exp) and all({k.arg for k in sc.keywords if k.arg in _TRN_PARAMS} <= exp and (kw is None or any(k.arg is None and isinstance(k.value, ast.Name) and k.value.id == kw for k in sc.keywords)) and all(isinstance(v := _kw(sc, p), ast.Name) and v.id == p for p in exp) for sc in supers)
    is_self = all_sup and kw is None and not exp and all(all(k.arg is not None for k in sc.keywords) and (td := _kw(sc, "translation_domain")) is not None and _valid_domain(td, key[0], envs, idx) and (ks := _resolve_keys(_kw(sc, "translation_key"), key[0], envs, idx)) is not None and bool(ks) and all(ks) and _resolve_ph(_kw(sc, "translation_placeholders"), safe_d, envs) is not None for sc in supers)
    return is_self, is_pass, supers, bad, init_fn

def audit_module_exceptions(rel_path: str, tree: ast.Module, *, exc_index: ExcIndex, strings_exceptions: Mapping[str, Any] | None = None) -> ModuleAuditResult:
    if rel_path not in exc_index.file_envs:
        index_module(rel_path, tree, exc_index)
    res = ModuleAuditResult()
    def _check_call(call: ast.Call, lbl: str, envs: tuple[_Env, ...], safe_dicts: Mapping[str, set[str]]) -> None:
        if any(kw.arg is None for kw in call.keywords):
            res.violations.append(ExcViolation(rel_path, call.lineno, f"{lbl} must pass explicit translation arguments (not **kwargs)")); return  # noqa: E702
        td, tk, ph = _kw(call, "translation_domain"), _kw(call, "translation_key"), _kw(call, "translation_placeholders")
        if td is None or tk is None or (isinstance(td, ast.Constant) and td.value is None) or (isinstance(tk, ast.Constant) and tk.value is None):
            res.violations.append(ExcViolation(rel_path, call.lineno, f"{lbl} must specify translation_domain=DOMAIN and translation_key=...")); return  # noqa: E702
        if not _valid_domain(td, rel_path, envs, exc_index):
            res.violations.append(ExcViolation(rel_path, call.lineno, f"{lbl} must set translation_domain to DOMAIN or 'myhome'"))
        if not (keys := _resolve_keys(tk, rel_path, envs, exc_index)) or any(not k for k in keys):
            res.violations.append(ExcViolation(rel_path, call.lineno, f"{lbl} translation_key must be a non-empty static string", "FRENCK-EXC-02")); return  # noqa: E702
        prov = _resolve_ph(ph, safe_dicts, envs)
        if strings_exceptions is None:
            if prov is None:
                res.violations.append(ExcViolation(rel_path, call.lineno, f"{lbl} passes dynamic or mutated translation_placeholders", "FRENCK-EXC-02"))
            return
        for key in keys:
            if key not in strings_exceptions:
                res.violations.append(ExcViolation(rel_path, call.lineno, f"Exception translation_key '{key}' is not defined in strings.json['exceptions']", "FRENCK-EXC-02"))
            elif prov is None:
                res.violations.append(ExcViolation(rel_path, call.lineno, f"Exception '{key}' passes dynamic or mutated translation_placeholders", "FRENCK-EXC-02"))
            else:
                ent = strings_exceptions[key]
                try:
                    req = extract_placeholders(str(ent.get("message", "")) if isinstance(ent, Mapping) else "")
                except ValueError as err:
                    res.violations.append(ExcViolation(rel_path, call.lineno, f"Exception '{key}' has malformed format template in strings.json: {err}", "FRENCK-EXC-02"))
                    continue
                if miss := sorted(req - prov):
                    res.violations.append(ExcViolation(rel_path, call.lineno, f"Exception '{key}' missing required translation_placeholders: {', '.join(miss)}", "FRENCK-EXC-02"))
                if ext := sorted(prov - req):
                    res.violations.append(ExcViolation(rel_path, call.lineno, f"Exception '{key}' passes unused translation_placeholders: {', '.join(ext)}", "FRENCK-EXC-02-EXTRA", "warning"))
    def _ha_val(expr: ast.expr, envs: tuple[_Env, ...]) -> ClassKey | None:
        if isinstance(expr, (ast.Name, ast.Attribute)):
            ck = _resolve_cls(expr, envs, exc_index)
            return ck if ck is not None and exc_index.is_ha_exception(ck) else None
        if isinstance(expr, ast.IfExp):
            return _ha_val(expr.body, envs) or _ha_val(expr.orelse, envs)
        if isinstance(expr, ast.BoolOp):
            return next((ck for v in expr.values if (ck := _ha_val(v, envs)) is not None), None)
        if isinstance(expr, ast.NamedExpr):
            return _ha_val(expr.value, envs)
        if isinstance(expr, ast.Subscript):
            return _ha_val(expr.value, envs)
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return next((ck for el in expr.elts if (ck := _ha_val(el, envs)) is not None), None)
        if isinstance(expr, ast.Dict):
            return next((ck for v in expr.values if (ck := _ha_val(v, envs)) is not None), None)
        return None
    def _visit(stmts: Sequence[ast.stmt], pref: str, envs: tuple[_Env, ...], safe_dicts: Mapping[str, set[str]], skip: set[int]) -> None:
        def _fn(fn: ast.FunctionDef | ast.AsyncFunctionDef, base: tuple[_Env, ...], fp: str, sk: set[int]) -> None:
            for s in (*fn.decorator_list, *fn.args.defaults, *(d for d in fn.args.kw_defaults if d is not None)):
                _walk(s)
            pn = _params(fn); fc = (*base, _scan_env(fn.body, rel_path, fp, base, exc_index, pn))  # noqa: E702
            _visit(fn.body, fp, fc, _analyze_dicts(fn.body, pn, fc)[0], sk)
        def _walk(node: ast.AST) -> None:
            if isinstance(node, ast.ClassDef):
                for s in (*node.decorator_list, *node.bases, *(k.value for k in node.keywords)):
                    _walk(s)
                cls_key, cp = (rel_path, f"{pref}{node.name}"), f"{pref}{node.name}."
                cc = (*envs, _scan_env(node.body, rel_path, cp, envs, exc_index, is_cls=True))
                is_node_ha = any((bk := _resolve_cls(b, envs, exc_index)) is not None and exc_index.is_ha_exception(bk) for b in node.bases)
                _, is_pass, supers, bad, init_fn = _inspect_init(cls_key, exc_index, node) if is_node_ha else (False, True, [], [], None)
                handled = {id(c) for c in (*supers, *bad)}
                if init_fn is not None:
                    res.exc_call_ids.update(handled)
                    for db in bad:
                        res.violations.append(ExcViolation(rel_path, db.lineno, f"{node.name}.__init__ must call super().__init__(...), not direct base __init__"))
                    if not (supers and _all_paths_super(init_fn.body, {id(c) for c in supers})):
                        res.violations.append(ExcViolation(rel_path, init_fn.lineno, f"{node.name}.__init__ must call super().__init__(...) on every control-flow path"))
                    if not is_pass:
                        pn = _params(init_fn)
                        if init_fn.args.kwarg is not None or (set(pn) & _TRN_PARAMS):
                            res.violations.append(ExcViolation(rel_path, init_fn.lineno, f"{node.name}.__init__ drops translation/**kwargs parameters"))
                        fc = (*envs, _scan_env(init_fn.body, rel_path, f"{cp}__init__.", envs, exc_index, pn))
                        fd, _ = _analyze_dicts(init_fn.body, pn, fc)
                        for sc in supers:
                            _check_call(sc, f"{node.name}.__init__", fc, fd)
                for it in node.body:
                    _fn(it, envs, f"{cp}{it.name}.", handled if it is init_fn else set()) if isinstance(it, (ast.FunctionDef, ast.AsyncFunctionDef)) else _visit([it], cp, cc, {}, set())
                return
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _fn(node, envs, f"{pref}{node.name}.", set()); return  # noqa: E702
            if isinstance(node, ast.Raise) and node.exc is not None:
                if isinstance(node.exc, ast.Call):
                    if isinstance(node.exc.func, (ast.Name, ast.Attribute)) and (ck := _resolve_cls(node.exc.func, envs, exc_index)) and exc_index.is_ha_exception(ck):
                        res.exc_raise_labels[id(node)] = node.exc.func.id if isinstance(node.exc.func, ast.Name) else node.exc.func.attr
                elif (ck := _ha_val(node.exc, envs)) is not None:
                    res.exc_raise_labels[id(node)] = lbl = ck[1].rsplit(".", 1)[-1]
                    res.violations.append(ExcViolation(rel_path, node.lineno, f"Bare {lbl} class raise without instantiation and translation arguments"))
            if isinstance(node, ast.Call) and id(node) not in skip:
                if isinstance(node.func, (ast.Name, ast.Attribute)):
                    if (ck := _resolve_cls(node.func, envs, exc_index)) is not None and exc_index.is_ha_exception(ck):
                        res.exc_call_ids.add(id(node))
                        if not exc_index.is_self_translating(ck):
                            _check_call(node, node.func.id if isinstance(node.func, ast.Name) else node.func.attr, envs, safe_dicts)
                elif (ck := _ha_val(node.func, envs)) is not None:
                    res.exc_call_ids.add(id(node))
                    res.violations.append(ExcViolation(rel_path, node.lineno, f"Dynamic or conditional HA exception call involving {ck[1].rsplit('.', 1)[-1]} is not allowed"))
            for ch in ast.iter_child_nodes(node):
                _walk(ch)
        for st in stmts:
            _walk(st)
    tc = (exc_index.file_envs[rel_path],)
    _visit(tree.body, "", tc, _analyze_dicts(tree.body, (), tc)[0], set())
    return res

def audit_locale_exceptions(repo_root: Path, strings_exceptions: Mapping[str, Any]) -> list[ExcViolation]:
    out: list[ExcViolation] = []
    expected: dict[str, set[str] | None] = {}
    st_rel = f"{COMPONENT_REL}/strings.json"
    for key, val in sorted(strings_exceptions.items()):
        msg = val.get("message") if isinstance(val, Mapping) else None
        if not isinstance(msg, str) or not msg.strip():
            out.append(ExcViolation(st_rel, 1, f"Exception key '{key}' missing or empty in {st_rel}", "FRENCK-EXC-02"))
            expected[key] = None
            continue
        try:
            expected[key] = extract_placeholders(msg)
        except ValueError as err:
            out.append(ExcViolation(st_rel, 1, f"Exception '{key}' has malformed format template in {st_rel}: {err}", "FRENCK-EXC-02"))
            expected[key] = None
    for locale in REQUIRED_LOCALES:
        rel, loc_file = f"{COMPONENT_REL}/translations/{locale}.json", repo_root / COMPONENT_REL / "translations" / f"{locale}.json"
        if not loc_file.is_file():
            out.append(ExcViolation(rel, 1, f"Required locale translation file {rel} is missing", "FRENCK-EXC-02")); continue  # noqa: E702
        try:
            loc_data = json.loads(loc_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as err:
            out.append(ExcViolation(rel, err.lineno, f"Invalid JSON in {rel}: {err.msg}", "FRENCK-EXC-02")); continue  # noqa: E702
        loc_exc = loc_data.get("exceptions") if isinstance(loc_data, Mapping) else None
        if not isinstance(loc_exc, Mapping):
            out.append(ExcViolation(rel, 1, f"{rel} is missing top-level 'exceptions' mapping", "FRENCK-EXC-02")); continue  # noqa: E702
        for key, req in sorted(expected.items()):
            msg = loc_exc.get(key, {}).get("message") if isinstance(loc_exc.get(key), Mapping) else None
            if not isinstance(msg, str) or not msg.strip():
                out.append(ExcViolation(rel, 1, f"Exception key '{key}' missing or empty in {rel}", "FRENCK-EXC-02"))
                continue
            try:
                got = extract_placeholders(msg)
            except ValueError as err:
                out.append(ExcViolation(rel, 1, f"Exception '{key}' has malformed format template in {rel}: {err}", "FRENCK-EXC-02"))
                continue
            if req is not None and got != req:
                out.append(ExcViolation(rel, 1, f"Exception '{key}' placeholder mismatch in {rel}: expected {sorted(req)}, got {sorted(got)}", "FRENCK-EXC-02"))
        for extra_key in sorted(set(loc_exc) - set(expected)):
            out.append(ExcViolation(rel, 1, f"Orphaned exception key '{extra_key}' in {rel} not in strings.json", "FRENCK-EXC-02"))
    return out

def build_exc_index(repo_root: Path) -> tuple[ExcIndex, list[tuple[str, ast.Module]]]:
    comp_dir, idx, parsed = repo_root / COMPONENT_REL, ExcIndex(), []
    for py_file in (sorted(comp_dir.rglob("*.py")) if comp_dir.is_dir() else ()):
        rel, tree = py_file.relative_to(repo_root).as_posix(), ast.parse(py_file.read_text(encoding="utf-8"))
        index_module(rel, tree, idx); parsed.append((rel, tree))  # noqa: E702
    return idx, parsed

def check_repo_exceptions(repo_root: Path) -> tuple[list[ExcViolation], int]:
    strings_path = repo_root / COMPONENT_REL / "strings.json"
    if not strings_path.is_file():
        return [ExcViolation(f"{COMPONENT_REL}/strings.json", 1, "strings.json is missing", "FRENCK-EXC-02")], 0
    st_exc = (json.loads(strings_path.read_text(encoding="utf-8")) or {}).get("exceptions")
    if not isinstance(st_exc, Mapping):
        return [ExcViolation(f"{COMPONENT_REL}/strings.json", 1, "strings.json is missing 'exceptions' mapping", "FRENCK-EXC-02")], 0
    idx, parsed = build_exc_index(repo_root)
    res_list = [audit_module_exceptions(rel, tree, exc_index=idx, strings_exceptions=st_exc) for rel, tree in parsed]
    return [*(v for r in res_list for v in r.violations), *audit_locale_exceptions(repo_root, st_exc)], sum(len(r.exc_call_ids) for r in res_list)
