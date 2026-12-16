"""Zero-import 4-point parameter lattice and bounded call-graph propagation (FR-1).

Provides:
- Lattice elements: ``Const``, ``FiniteSet``, ``EmptyOrNone``, ``Top``, ``Bottom``
  with ``join`` and ``meet`` operations.
- AST module and function indexer resolving BOTH top-level and function-local
  lazy imports (including relative imports) and decorator entrypoints
  (``@cisternal.tool``, ``@tool``, FastMCP ``@server.tool``/``@mcp.tool``,
  and Cyclopts ``@*.command``).
- Bounded inter-procedural call-graph propagation from wrappers into engine callees,
  conservatively widening ``*args``, ``**kwargs``, ``os.environ``, ``getattr``, and
  untyped ``dict.get`` to ``Top``, while flagging wrapper-pinned constants that
  shadow parameters or make callee branches ``ProvablyWrapperDead``.
"""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

MAX_FINITE_SET_SIZE = 16
MAX_CALL_DEPTH = 5

Reachability = Literal[
    "Reachable",
    "ProvablyWrapperDead",
    "DataGated",
    "UnresolvedTop",
]


def _typed_key(value: Any) -> tuple[type[Any], Any]:
    """Differentiate ``True`` from ``1`` and ``False`` from ``0`` in sets."""
    return (type(value), value)


def _is_empty_or_none_literal(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, (str, bytes, tuple, list, dict, set, frozenset)):
        return len(value) == 0
    return False


class LatticeValue:
    """Base class for the 4-point parameter abstract domain."""

    def is_top(self) -> bool:
        return isinstance(self, Top)

    def is_bottom(self) -> bool:
        return isinstance(self, Bottom)

    def is_empty_or_none(self) -> bool:
        return isinstance(self, EmptyOrNone)

    def truthiness(self) -> bool | None:
        """Return static truthiness if known, else ``None``."""
        return None


@dataclass(frozen=True)
class Bottom(LatticeValue):
    """Unreachable / uninitialized lattice element."""

    def __repr__(self) -> str:
        return "Bottom()"


@dataclass(frozen=True)
class EmptyOrNone(LatticeValue):
    """Represents ``None`` or an empty string/collection."""

    def truthiness(self) -> bool | None:
        return False

    def __repr__(self) -> str:
        return "EmptyOrNone()"


@dataclass(frozen=True)
class Const(LatticeValue):
    """Represents a single concrete compile-time constant."""

    value: Any

    def truthiness(self) -> bool | None:
        if isinstance(self.value, (bool, int, float, str, bytes)):
            return bool(self.value)
        if self.value is None:
            return False
        return None

    def __repr__(self) -> str:
        return f"Const({self.value!r})"


@dataclass(frozen=True)
class FiniteSet(LatticeValue):
    """Represents a small bounded disjunction of concrete constants."""

    values: frozenset[Any]

    def __post_init__(self) -> None:
        if not isinstance(self.values, frozenset):
            object.__setattr__(self, "values", frozenset(self.values))

    def truthiness(self) -> bool | None:
        if not self.values:
            return None
        bools = {bool(v) for v in self.values}
        if len(bools) == 1:
            return next(iter(bools))
        return None

    def __repr__(self) -> str:
        ordered = sorted(self.values, key=lambda v: (type(v).__name__, repr(v)))
        return f"FiniteSet({ordered!r})"


@dataclass(frozen=True)
class Top(LatticeValue):
    """Conservative unknown / dynamic value."""

    reason: str = ""

    def __repr__(self) -> str:
        return f"Top({self.reason!r})" if self.reason else "Top()"


BOTTOM = Bottom()
EMPTY_OR_NONE = EmptyOrNone()
TOP = Top()


def from_constant(value: Any) -> LatticeValue:
    """Convert a Python literal constant into a lattice element."""
    if _is_empty_or_none_literal(value):
        return EMPTY_OR_NONE
    try:
        hash(value)
    except TypeError:
        return Top("unhashable_constant")
    return Const(value)


def _same_typed_value(a: Any, b: Any) -> bool:
    return type(a) is type(b) and a == b


def _normalize_set(items: Iterable[Any]) -> LatticeValue:
    deduped: dict[tuple[type[Any], Any], Any] = {}
    for item in items:
        try:
            key = _typed_key(item)
            hash(key)
        except TypeError:
            return Top("unhashable_set_element")
        deduped[key] = item

    if not deduped:
        return BOTTOM
    if len(deduped) > MAX_FINITE_SET_SIZE:
        return Top("finite_set_widened")
    if len(deduped) == 1:
        only = next(iter(deduped.values()))
        return EMPTY_OR_NONE if _is_empty_or_none_literal(only) else Const(only)
    if all(_is_empty_or_none_literal(v) for v in deduped.values()):
        return EMPTY_OR_NONE
    return FiniteSet(frozenset(deduped.values()))


def join(a: LatticeValue, b: LatticeValue) -> LatticeValue:
    """Least upper bound on the 4-point parameter lattice."""
    if isinstance(a, Bottom):
        return b
    if isinstance(b, Bottom):
        return a
    if isinstance(a, Top):
        return a
    if isinstance(b, Top):
        return b

    if isinstance(a, EmptyOrNone) and isinstance(b, EmptyOrNone):
        return EMPTY_OR_NONE

    vals_a: list[Any] = (
        [None]
        if isinstance(a, EmptyOrNone)
        else [a.value]
        if isinstance(a, Const)
        else list(a.values)
        if isinstance(a, FiniteSet)
        else []
    )
    vals_b: list[Any] = (
        [None]
        if isinstance(b, EmptyOrNone)
        else [b.value]
        if isinstance(b, Const)
        else list(b.values)
        if isinstance(b, FiniteSet)
        else []
    )
    return _normalize_set([*vals_a, *vals_b])


def meet(a: LatticeValue, b: LatticeValue) -> LatticeValue:
    """Greatest lower bound on the 4-point parameter lattice."""
    if isinstance(a, Bottom) or isinstance(b, Bottom):
        return BOTTOM
    if isinstance(a, Top):
        return b
    if isinstance(b, Top):
        return a

    if isinstance(a, EmptyOrNone) and isinstance(b, EmptyOrNone):
        return EMPTY_OR_NONE

    if isinstance(a, EmptyOrNone):
        if isinstance(b, Const):
            return EMPTY_OR_NONE if _is_empty_or_none_literal(b.value) else BOTTOM
        if isinstance(b, FiniteSet):
            return EMPTY_OR_NONE if any(_is_empty_or_none_literal(v) for v in b.values) else BOTTOM
    if isinstance(b, EmptyOrNone):
        return meet(b, a)

    if isinstance(a, Const) and isinstance(b, Const):
        return a if _same_typed_value(a.value, b.value) else BOTTOM

    if isinstance(a, Const) and isinstance(b, FiniteSet):
        return a if any(_same_typed_value(a.value, v) for v in b.values) else BOTTOM
    if isinstance(b, Const) and isinstance(a, FiniteSet):
        return meet(b, a)

    if isinstance(a, FiniteSet) and isinstance(b, FiniteSet):
        keys_b = {_typed_key(v) for v in b.values}
        inter = [v for v in a.values if _typed_key(v) in keys_b]
        return _normalize_set(inter)

    return BOTTOM


# ---------------------------------------------------------------------------
# AST Indexing & Import Resolution
# ---------------------------------------------------------------------------

_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".worktrees",
        "build",
        "dist",
        "node_modules",
        ".fastembed_cache",
        ".praxia",
    }
)

_ARG_NOQA_RE = re.compile(r"#\s*noqa:\s*[^\n]*ARG\d+")


@dataclass(frozen=True)
class ParamSpec:
    """Static description of a function parameter."""

    name: str
    kind: Literal["posonly", "pos_or_kw", "vararg", "kwonly", "kwarg"]
    has_default: bool
    default_lattice: LatticeValue
    annotation: str | None = None
    has_arg_noqa: bool = False


@dataclass(frozen=True)
class DecoratorInfo:
    """Recognized entrypoint/surface decorator on a function."""

    kind: Literal["cisternal_tool", "fastmcp_tool", "cyclopts_command", "other"]
    raw_name: str
    tool_name: str | None = None
    registry: str | None = None
    cli_group: str | None = None
    cli_name: str | None = None
    app_var: str | None = None


@dataclass(frozen=True)
class CallSite:
    """A resolved or unresolved call site inside a function body."""

    caller_fqname: str
    callee_name: str
    callee_fqname: str | None
    line: int
    col: int
    pos_args: tuple[ast.expr, ...]
    kw_args: dict[str, ast.expr]
    has_star_args: bool = False
    has_double_star_kwargs: bool = False
    is_awaited: bool = False


@dataclass
class FunctionInfo:
    """Indexed function metadata and local symbol/call-site summary."""

    module: str
    qualname: str
    fqname: str
    file_path: Path
    line: int
    end_line: int
    is_async: bool
    is_test: bool
    params: list[ParamSpec]
    decorators: list[DecoratorInfo]
    node: ast.FunctionDef | ast.AsyncFunctionDef
    local_imports: dict[str, str] = field(default_factory=dict)
    call_sites: list[CallSite] = field(default_factory=list)
    used_names: set[str] = field(default_factory=set)
    parent_class: str | None = None
    surface_kind: Literal["mcp", "cli", "both", "internal"] = "internal"
    surface_name: str | None = None
    cli_command_name: str | None = None


@dataclass
class ModuleInfo:
    """Indexed Python module."""

    module: str
    file_path: Path
    is_test: bool
    is_package_init: bool
    tree: ast.Module
    imports: dict[str, str] = field(default_factory=dict)
    exports: set[str] = field(default_factory=set)
    functions: dict[str, FunctionInfo] = field(default_factory=dict)
    cyclopts_apps: dict[str, str] = field(default_factory=dict)
    cyclopts_app_mounts: list[tuple[str, str]] = field(default_factory=list)
    codepath_markers: list[tuple[str, str, int, str | None]] = field(default_factory=list)


@dataclass
class CodebaseIndex:
    """Indexed Python codebase (production + tests)."""

    repo_path: Path
    source_root: Path
    modules: dict[str, ModuleInfo] = field(default_factory=dict)
    functions: dict[str, FunctionInfo] = field(default_factory=dict)
    top_level_exports: set[str] = field(default_factory=set)
    package_exports: set[str] = field(default_factory=set)
    test_referenced_names: dict[str, set[str]] = field(default_factory=dict)


def _is_test_path(path: Path, repo_path: Path) -> bool:
    rel = path.relative_to(repo_path)
    parts = rel.parts
    if "tests" in parts or "test" in parts:
        return True
    return path.name.startswith("test_") or path.name.endswith("_test.py")


def _detect_source_root(repo_path: Path) -> Path:
    src_dir = repo_path / "src"
    if src_dir.is_dir():
        return src_dir
    return repo_path


def _path_to_module_name(file_path: Path, source_root: Path, repo_path: Path) -> str:
    try:
        rel = file_path.relative_to(source_root)
    except ValueError:
        rel = file_path.relative_to(repo_path)
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) if parts else file_path.stem


def _resolve_relative_module(current_module: str, is_pkg_init: bool, level: int, mod: str | None) -> str:
    if level == 0:
        return mod or ""
    parts = current_module.split(".") if current_module else []
    if not is_pkg_init and parts:
        parts = parts[:-1]
    up = level - 1
    if up > 0:
        parts = parts[:-up] if up <= len(parts) else []
    if mod:
        return ".".join([*parts, mod]) if parts else mod
    return ".".join(parts)


def _collect_imports_from_stmt(
    stmt: ast.Import | ast.ImportFrom,
    current_module: str,
    is_pkg_init: bool,
    target: dict[str, str],
) -> None:
    if isinstance(stmt, ast.Import):
        for alias in stmt.names:
            bound = alias.asname or alias.name.split(".")[0]
            if alias.asname:
                target[bound] = alias.name
            else:
                target[bound] = alias.name.split(".")[0]
                if "." in alias.name:
                    target[alias.name] = alias.name
    elif isinstance(stmt, ast.ImportFrom):
        base_mod = _resolve_relative_module(current_module, is_pkg_init, stmt.level, stmt.module)
        for alias in stmt.names:
            if alias.name == "*":
                continue
            bound = alias.asname or alias.name
            target[bound] = f"{base_mod}.{alias.name}" if base_mod else alias.name


def _literal_from_ast(node: ast.expr | None) -> LatticeValue:
    if node is None:
        return Top("missing_expr")
    if isinstance(node, ast.Constant):
        return from_constant(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        if isinstance(node.operand, ast.Constant) and isinstance(node.operand.value, (int, float)):
            return from_constant(-node.operand.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = _literal_from_ast(node.operand)
        t = inner.truthiness()
        if t is not None:
            return Const(not t)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)) and len(node.elts) == 0:
        return EMPTY_OR_NONE
    if isinstance(node, ast.Dict) and len(node.keys) == 0:
        return EMPTY_OR_NONE
    if isinstance(node, (ast.Tuple, ast.Set, ast.List)) and len(node.elts) <= MAX_FINITE_SET_SIZE:
        items: list[Any] = []
        for elt in node.elts:
            v = _literal_from_ast(elt)
            if isinstance(v, Const):
                items.append(v.value)
            elif isinstance(v, EmptyOrNone):
                items.append(None)
            else:
                return Top("non_constant_container")
        return _normalize_set(items)
    return Top("non_literal_expr")


def _extract_const_str(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _dotted_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _parse_decorator(dec: ast.expr, fn_name: str, cyclopts_apps: dict[str, str]) -> DecoratorInfo:
    call_node: ast.Call | None = dec if isinstance(dec, ast.Call) else None
    target_expr = call_node.func if call_node is not None else dec
    raw = _dotted_name(target_expr)
    kw: dict[str, ast.expr] = {}
    if call_node is not None:
        for k in call_node.keywords:
            if k.arg is not None:
                kw[k.arg] = k.value

    if raw in ("tool", "cisternal.tool") or raw.endswith(".cisternal.tool"):
        tool_name = _extract_const_str(kw.get("name")) or fn_name
        registry = _extract_const_str(kw.get("registry")) or "default"
        cli_group_node = kw.get("cli_group")
        cli_group = _extract_const_str(cli_group_node)
        if cli_group is None and isinstance(cli_group_node, ast.Tuple):
            segs = [_extract_const_str(e) for e in cli_group_node.elts]
            if all(s is not None for s in segs):
                cli_group = " ".join(s for s in segs if s is not None)
        cli_name = _extract_const_str(kw.get("cli_name"))
        return DecoratorInfo(
            kind="cisternal_tool",
            raw_name=raw,
            tool_name=tool_name,
            registry=registry,
            cli_group=cli_group,
            cli_name=cli_name,
        )

    if raw in ("mcp.tool", "server.tool", "fastmcp.tool") or (
        raw.endswith(".tool") and raw not in ("cisternal.tool",)
    ):
        tool_name = _extract_const_str(kw.get("name"))
        if tool_name is None and call_node is not None and call_node.args:
            tool_name = _extract_const_str(call_node.args[0])
        return DecoratorInfo(
            kind="fastmcp_tool",
            raw_name=raw,
            tool_name=tool_name or fn_name,
        )

    if raw.endswith(".command"):
        app_var = raw.rsplit(".", 1)[0]
        cmd_name = _extract_const_str(kw.get("name"))
        if cmd_name is None and call_node is not None and call_node.args:
            cmd_name = _extract_const_str(call_node.args[0])
        group_name = cyclopts_apps.get(app_var)
        return DecoratorInfo(
            kind="cyclopts_command",
            raw_name=raw,
            cli_group=group_name,
            cli_name=cmd_name or fn_name,
            app_var=app_var,
        )

    return DecoratorInfo(kind="other", raw_name=raw)


def _extract_params(
    node: ast.FunctionDef | ast.AsyncFunctionDef, source_lines: Sequence[str]
) -> list[ParamSpec]:
    args = node.args
    params: list[ParamSpec] = []

    positional = [*args.posonlyargs, *args.args]
    num_pos = len(positional)
    num_def = len(args.defaults)
    first_def_idx = num_pos - num_def

    for idx, arg in enumerate(positional):
        has_def = idx >= first_def_idx
        def_expr = args.defaults[idx - first_def_idx] if has_def else None
        def_lat = _literal_from_ast(def_expr) if has_def else TOP
        line_text = (
            source_lines[arg.lineno - 1]
            if 1 <= arg.lineno <= len(source_lines)
            else ""
        )
        kind: Literal["posonly", "pos_or_kw"] = (
            "posonly" if idx < len(args.posonlyargs) else "pos_or_kw"
        )
        params.append(
            ParamSpec(
                name=arg.arg,
                kind=kind,
                has_default=has_def,
                default_lattice=def_lat,
                annotation=ast.unparse(arg.annotation) if arg.annotation else None,
                has_arg_noqa=bool(_ARG_NOQA_RE.search(line_text)),
            )
        )

    if args.vararg is not None:
        params.append(
            ParamSpec(
                name=args.vararg.arg,
                kind="vararg",
                has_default=False,
                default_lattice=Top("vararg"),
                annotation=ast.unparse(args.vararg.annotation) if args.vararg.annotation else None,
            )
        )

    for arg, kw_def in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        has_def = kw_def is not None
        def_lat = _literal_from_ast(kw_def) if has_def else TOP
        line_text = (
            source_lines[arg.lineno - 1]
            if 1 <= arg.lineno <= len(source_lines)
            else ""
        )
        params.append(
            ParamSpec(
                name=arg.arg,
                kind="kwonly",
                has_default=has_def,
                default_lattice=def_lat,
                annotation=ast.unparse(arg.annotation) if arg.annotation else None,
                has_arg_noqa=bool(_ARG_NOQA_RE.search(line_text)),
            )
        )

    if args.kwarg is not None:
        params.append(
            ParamSpec(
                name=args.kwarg.arg,
                kind="kwarg",
                has_default=False,
                default_lattice=Top("kwarg"),
                annotation=ast.unparse(args.kwarg.annotation) if args.kwarg.annotation else None,
            )
        )

    return params


def _iter_module_bindings(tree: ast.Module) -> list[tuple[str, ast.expr]]:
    """Return top-level ``name = value`` and ``name: T = value`` bindings."""
    bindings: list[tuple[str, ast.expr]] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    bindings.append((tgt.id, stmt.value))
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            bindings.append((stmt.target.id, stmt.value))
    return bindings


def _resolve_lazy_target_module(target_mod: str, pkg_module: str) -> str:
    if not target_mod.startswith("."):
        return target_mod
    dots = len(target_mod) - len(target_mod.lstrip("."))
    rest = target_mod.lstrip(".")
    parts = pkg_module.split(".") if pkg_module else []
    if dots > 1:
        parts = parts[: max(0, len(parts) - (dots - 1))]
    base = ".".join(parts)
    if rest and base:
        return f"{base}.{rest}"
    return rest or base


def _extract_exports(tree: ast.Module) -> set[str]:
    exports: set[str] = set()
    for name, value in _iter_module_bindings(tree):
        if name == "__all__":
            if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
                for elt in value.elts:
                    s = _extract_const_str(elt)
                    if s:
                        exports.add(s)
        elif name in ("_LAZY", "_SUBMODULE_MAP") or name.endswith("_LAZY"):
            if isinstance(value, ast.Dict):
                for k in value.keys:
                    s = _extract_const_str(k)
                    if s:
                        exports.add(s)
    return exports


def _extract_lazy_reexports(tree: ast.Module, pkg_module: str) -> set[str]:
    """Resolve lazy export maps (``_LAZY``, ``_SUBMODULE_MAP``, ``*_LAZY``) to ``mod:attr``."""
    reexports: set[str] = set()
    for name, value in _iter_module_bindings(tree):
        if not (name in ("_LAZY", "_SUBMODULE_MAP") or name.endswith("_LAZY")):
            continue
        if not isinstance(value, ast.Dict):
            continue
        for k_node, v_node in zip(value.keys, value.values, strict=False):
            sym = _extract_const_str(k_node)
            if not sym:
                continue
            v_str = _extract_const_str(v_node)
            if v_str:
                target_mod = _resolve_lazy_target_module(v_str, pkg_module)
                if target_mod:
                    reexports.add(f"{target_mod}:{sym}")
                continue
            if isinstance(v_node, ast.Tuple) and len(v_node.elts) == 2:
                mod_str = _extract_const_str(v_node.elts[0])
                attr_str = _extract_const_str(v_node.elts[1])
                if mod_str and attr_str:
                    target_mod = _resolve_lazy_target_module(mod_str, pkg_module)
                    if target_mod:
                        reexports.add(f"{target_mod}:{attr_str}")
    return reexports


def _scan_cyclopts_apps(tree: ast.Module) -> tuple[dict[str, str], list[tuple[str, str]]]:
    apps: dict[str, str] = {}
    mounts: list[tuple[str, str]] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call):
            fn_name = _dotted_name(stmt.value.func)
            if fn_name in ("cyclopts.App", "App"):
                app_name = None
                for kw in stmt.value.keywords:
                    if kw.arg == "name":
                        app_name = _extract_const_str(kw.value)
                if app_name is None and stmt.value.args:
                    app_name = _extract_const_str(stmt.value.args[0])
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        apps[tgt.id] = app_name or tgt.id
        elif (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Attribute)
            and stmt.value.func.attr == "command"
            and isinstance(stmt.value.func.value, ast.Name)
            and stmt.value.args
            and isinstance(stmt.value.args[0], ast.Name)
        ):
            parent_app = stmt.value.func.value.id
            child_app = stmt.value.args[0].id
            mounts.append((parent_app, child_app))
    return apps, mounts


class _FunctionBodyScanner(ast.NodeVisitor):
    """Collect local imports, used variable names, and call sites inside a function."""

    def __init__(self, current_module: str, is_pkg_init: bool, caller_fqname: str) -> None:
        self.current_module = current_module
        self.is_pkg_init = is_pkg_init
        self.caller_fqname = caller_fqname
        self.local_imports: dict[str, str] = {}
        self.used_names: set[str] = set()
        self.calls: list[CallSite] = []
        self._in_await = False

    def visit_Import(self, node: ast.Import) -> None:
        _collect_imports_from_stmt(node, self.current_module, self.is_pkg_init, self.local_imports)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        _collect_imports_from_stmt(node, self.current_module, self.is_pkg_init, self.local_imports)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self.used_names.add(node.id)

    def visit_Await(self, node: ast.Await) -> None:
        prev = self._in_await
        self._in_await = True
        self.visit(node.value)
        self._in_await = prev

    def visit_Call(self, node: ast.Call) -> None:
        callee_name = _dotted_name(node.func)
        pos_args = tuple(a for a in node.args if not isinstance(a, ast.Starred))
        has_star = any(isinstance(a, ast.Starred) for a in node.args)
        kw_args: dict[str, ast.expr] = {}
        has_double_star = False
        for k in node.keywords:
            if k.arg is None:
                has_double_star = True
            else:
                kw_args[k.arg] = k.value

        if callee_name:
            self.calls.append(
                CallSite(
                    caller_fqname=self.caller_fqname,
                    callee_name=callee_name,
                    callee_fqname=None,
                    line=node.lineno,
                    col=node.col_offset,
                    pos_args=pos_args,
                    kw_args=kw_args,
                    has_star_args=has_star,
                    has_double_star_kwargs=has_double_star,
                    is_awaited=self._in_await,
                )
            )
        prev = self._in_await
        self._in_await = False
        self.generic_visit(node)
        self._in_await = prev

    def _visit_fn_node(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        # Nested functions are indexed separately if needed; don't bleed nested loads
        # into outer parameter usage unless captured as closure.
        for dec in node.decorator_list:
            self.visit(dec)
        for default in node.args.defaults:
            self.visit(default)
        for kw_default in node.args.kw_defaults:
            if kw_default is not None:
                self.visit(kw_default)
        for stmt in node.body:
            self.visit(stmt)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_fn_node(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_fn_node(node)


def _resolve_symbol_to_fqname(
    name: str,
    local_imports: dict[str, str],
    module_imports: dict[str, str],
    current_module: str,
    functions: dict[str, FunctionInfo],
    modules: dict[str, ModuleInfo],
) -> str | None:
    if not name:
        return None

    # 1. Exact same-module function match
    same_mod_fq = f"{current_module}:{name}"
    if same_mod_fq in functions:
        return same_mod_fq

    # 2. Local or module-level import lookup
    head, *rest = name.split(".")
    sym_table = {**module_imports, **local_imports}

    if name in sym_table:
        target = sym_table[name]
        # target may be "pkg.mod.func" -> convert last dot to ":"
        if "." in target:
            mod_part, fn_part = target.rsplit(".", 1)
            cand = f"{mod_part}:{fn_part}"
            if cand in functions:
                return cand
            # Might be a re-export in __init__.py -> check if mod_part is a package
            mod_info = modules.get(mod_part)
            if mod_info and fn_part in mod_info.imports:
                re_target = mod_info.imports[fn_part]
                if "." in re_target:
                    m2, f2 = re_target.rsplit(".", 1)
                    if f"{m2}:{f2}" in functions:
                        return f"{m2}:{f2}"
        return None

    if head in sym_table and rest:
        base = sym_table[head]
        full_mod_fn = f"{base}.{'.'.join(rest)}"
        if "." in full_mod_fn:
            mod_part, fn_part = full_mod_fn.rsplit(".", 1)
            cand = f"{mod_part}:{fn_part}"
            if cand in functions:
                return cand
            # Try class method: pkg.mod:Class.method
            if len(rest) >= 2:
                mod_cand = f"{base}.{'.'.join(rest[:-2])}" if len(rest) > 2 else base
                cls_method = f"{rest[-2]}.{rest[-1]}"
                cand2 = f"{mod_cand}:{cls_method}"
                if cand2 in functions:
                    return cand2
    return None


def _iter_python_files(repo_path: Path) -> list[Path]:
    """Walk ``repo_path`` pruning dot-dirs and ignored dirs before descending."""
    skip_dirs = _IGNORED_DIRS | {"fixtures", "golden", "logs", "data"}
    files: list[Path] = []
    for root, dirnames, filenames in os.walk(repo_path):
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and d not in skip_dirs
        )
        root_p = Path(root)
        for fname in sorted(filenames):
            if fname.endswith(".py"):
                files.append(root_p / fname)
    return files


def index_codebase(repo_path: Path) -> CodebaseIndex:
    """Parse all Python modules in ``repo_path`` without importing any target code."""
    repo_path = repo_path.resolve()
    source_root = _detect_source_root(repo_path)
    idx = CodebaseIndex(repo_path=repo_path, source_root=source_root)

    py_files = _iter_python_files(repo_path)
    for file_path in py_files:
        try:
            source = file_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(file_path))
        except (OSError, SyntaxError):
            continue

        source_lines = source.splitlines()
        is_test = _is_test_path(file_path, repo_path)
        is_pkg_init = file_path.name == "__init__.py"
        if is_test:
            # Fast-path test files: collect imported symbols and called/loaded names only.
            mod_name = _path_to_module_name(file_path, repo_path, repo_path)
            test_imports: dict[str, str] = {}
            test_names: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    _collect_imports_from_stmt(node, mod_name, False, test_imports)
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    test_names.add(node.id)
                elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                    test_names.add(node.attr)
            for sym_name in test_names:
                resolved = test_imports.get(sym_name)
                if resolved and "." in resolved:
                    m_part, f_part = resolved.rsplit(".", 1)
                    idx.test_referenced_names.setdefault(f"{m_part}:{f_part}", set()).add(mod_name)
                idx.test_referenced_names.setdefault(f"*:{sym_name}", set()).add(mod_name)
            continue

        mod_name = _path_to_module_name(file_path, source_root, repo_path)

        cyclopts_apps, mounts = _scan_cyclopts_apps(tree)
        mod_info = ModuleInfo(
            module=mod_name,
            file_path=file_path,
            is_test=is_test,
            is_package_init=is_pkg_init,
            tree=tree,
            exports=_extract_exports(tree),
            cyclopts_apps=cyclopts_apps,
            cyclopts_app_mounts=mounts,
        )

        # Scan top-level imports (plus module-level try/if-TYPE_CHECKING imports)
        for stmt in tree.body:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                _collect_imports_from_stmt(stmt, mod_name, is_pkg_init, mod_info.imports)
            elif isinstance(stmt, ast.Try):
                for sub_stmt in (*stmt.body, *stmt.handlers, *stmt.orelse, *stmt.finalbody):
                    if isinstance(sub_stmt, (ast.Import, ast.ImportFrom)):
                        _collect_imports_from_stmt(sub_stmt, mod_name, is_pkg_init, mod_info.imports)
                    elif isinstance(sub_stmt, ast.ExceptHandler):
                        for h_stmt in sub_stmt.body:
                            if isinstance(h_stmt, (ast.Import, ast.ImportFrom)):
                                _collect_imports_from_stmt(h_stmt, mod_name, is_pkg_init, mod_info.imports)
            elif isinstance(stmt, ast.If):
                test_str = ast.unparse(stmt.test)
                if "TYPE_CHECKING" in test_str:
                    for sub_stmt in (*stmt.body, *stmt.orelse):
                        if isinstance(sub_stmt, (ast.Import, ast.ImportFrom)):
                            _collect_imports_from_stmt(sub_stmt, mod_name, is_pkg_init, mod_info.imports)

        def _register_fn(
            fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
            qualname: str,
            parent_class: str | None,
            *,
            m_info: ModuleInfo = mod_info,
            m_name: str = mod_name,
            f_path: Path = file_path,
            s_lines: list[str] = source_lines,
            test_flag: bool = is_test,
            pkg_init: bool = is_pkg_init,
            apps_map: dict[str, str] = cyclopts_apps,
        ) -> None:
            fqname = f"{m_name}:{qualname}"
            decorators = [_parse_decorator(d, fn_node.name, apps_map) for d in fn_node.decorator_list]
            params = _extract_params(fn_node, s_lines)
            scanner = _FunctionBodyScanner(m_name, pkg_init, fqname)
            for body_stmt in fn_node.body:
                scanner.visit(body_stmt)

            surface_kind: Literal["mcp", "cli", "both", "internal"] = "internal"
            surface_name: str | None = None
            cli_command_name: str | None = None
            has_mcp = False
            has_cli = False
            for dec in decorators:
                if dec.kind in ("cisternal_tool", "fastmcp_tool"):
                    has_mcp = True
                    surface_name = dec.tool_name or fn_node.name
                    if dec.cli_name or dec.cli_group:
                        has_cli = True
                        cli_command_name = (
                            f"{dec.cli_group} {dec.cli_name or surface_name}"
                            if dec.cli_group
                            else (dec.cli_name or surface_name)
                        )
                elif dec.kind == "cyclopts_command":
                    has_cli = True
                    cmd_part = dec.cli_name or fn_node.name
                    cli_command_name = f"{dec.cli_group} {cmd_part}" if dec.cli_group else cmd_part
                    if surface_name is None:
                        surface_name = cli_command_name

            if has_mcp and has_cli:
                surface_kind = "both"
            elif has_mcp:
                surface_kind = "mcp"
            elif has_cli:
                surface_kind = "cli"

            fn_info = FunctionInfo(
                module=m_name,
                qualname=qualname,
                fqname=fqname,
                file_path=f_path,
                line=fn_node.lineno,
                end_line=getattr(fn_node, "end_lineno", fn_node.lineno) or fn_node.lineno,
                is_async=isinstance(fn_node, ast.AsyncFunctionDef),
                is_test=test_flag,
                params=params,
                decorators=decorators,
                node=fn_node,
                local_imports=scanner.local_imports,
                call_sites=scanner.calls,
                used_names=scanner.used_names,
                parent_class=parent_class,
                surface_kind=surface_kind,
                surface_name=surface_name,
                cli_command_name=cli_command_name,
            )
            m_info.functions[qualname] = fn_info
            idx.functions[fqname] = fn_info

            # Record semantic cisternal.codepath(...) markers inside this function
            for call in scanner.calls:
                if call.callee_name in ("codepath", "cisternal.codepath") or call.callee_name.endswith(
                    ".codepath"
                ):
                    cp_id = _extract_const_str(call.pos_args[0]) if call.pos_args else None
                    if cp_id is None and "codepath_id" in call.kw_args:
                        cp_id = _extract_const_str(call.kw_args["codepath_id"])
                    if cp_id:
                        explicit_gc = (
                            _extract_const_str(call.kw_args["guard_class"])
                            if "guard_class" in call.kw_args
                            else None
                        )
                        m_info.codepath_markers.append((cp_id, fqname, call.line, explicit_gc))

        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _register_fn(stmt, stmt.name, None)
            elif isinstance(stmt, ast.ClassDef):
                for member in stmt.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        _register_fn(member, f"{stmt.name}.{member.name}", stmt.name)

        idx.modules[mod_name] = mod_info
        if not is_test and is_pkg_init and mod_name:
            resolved_exports: set[str] = set(_extract_lazy_reexports(tree, mod_name))
            for sym in mod_info.exports:
                if sym in mod_info.functions:
                    resolved_exports.add(f"{mod_name}:{sym}")
                elif sym in mod_info.imports and "." in mod_info.imports[sym]:
                    target_mod, target_attr = mod_info.imports[sym].rsplit(".", 1)
                    resolved_exports.add(f"{target_mod}:{target_attr}")
            idx.package_exports.update(resolved_exports)
            if "." not in mod_name:
                idx.top_level_exports.update(resolved_exports)

    # Resolve call-site targets across modules once all functions are indexed
    for fn_info in idx.functions.values():
        mod_info = idx.modules[fn_info.module]
        resolved_calls: list[CallSite] = []
        for call in fn_info.call_sites:
            target = _resolve_symbol_to_fqname(
                call.callee_name,
                fn_info.local_imports,
                mod_info.imports,
                fn_info.module,
                idx.functions,
                idx.modules,
            )
            resolved_calls.append(
                CallSite(
                    caller_fqname=call.caller_fqname,
                    callee_name=call.callee_name,
                    callee_fqname=target,
                    line=call.line,
                    col=call.col,
                    pos_args=call.pos_args,
                    kw_args=call.kw_args,
                    has_star_args=call.has_star_args,
                    has_double_star_kwargs=call.has_double_star_kwargs,
                    is_awaited=call.is_awaited,
                )
            )
        fn_info.call_sites = resolved_calls

    return idx


# ---------------------------------------------------------------------------
# Expression Abstract Evaluator & Bounded Call-Graph Lattice Propagation
# ---------------------------------------------------------------------------


_TOP_ATTR_MODULES = frozenset({"os.environ", "environ"})
_TOP_CALL_NAMES = frozenset({"getattr", "os.getenv", "getenv", "os.environ.get", "environ.get"})


def evaluate_expr(expr: ast.expr, env: dict[str, LatticeValue]) -> LatticeValue:
    """Evaluate an AST expression in an abstract lattice environment."""
    if isinstance(expr, ast.Constant):
        return from_constant(expr.value)

    if isinstance(expr, ast.Name):
        if expr.id in env:
            return env[expr.id]
        return Top(f"free_var:{expr.id}")

    if isinstance(expr, ast.Attribute):
        dotted = _dotted_name(expr)
        if dotted in _TOP_ATTR_MODULES or dotted.startswith("os.environ"):
            return Top("os.environ")
        return Top(f"attr:{dotted or expr.attr}")

    if isinstance(expr, ast.Subscript):
        dotted = _dotted_name(expr.value)
        if dotted in _TOP_ATTR_MODULES or dotted.startswith("os.environ"):
            return Top("os.environ")
        return Top("subscript")

    if isinstance(expr, ast.UnaryOp):
        operand = evaluate_expr(expr.operand, env)
        if isinstance(expr.op, ast.Not):
            t = operand.truthiness()
            if t is not None:
                return Const(not t)
            return Top("not_expr")
        if isinstance(expr.op, ast.USub) and isinstance(operand, Const):
            if isinstance(operand.value, (int, float)) and not isinstance(operand.value, bool):
                return Const(-operand.value)
        return Top("unary_op")

    if isinstance(expr, ast.BoolOp):
        vals = [evaluate_expr(v, env) for v in expr.values]
        if isinstance(expr.op, ast.Or):
            # Evaluate Python short-circuit `a or b`
            acc: LatticeValue = BOTTOM
            for v in vals:
                t = v.truthiness()
                if t is True:
                    if isinstance(acc, Bottom):
                        return v
                    return join(acc, v)
                if t is False:
                    continue
                acc = join(acc, v) if not isinstance(acc, Bottom) else v
            if isinstance(acc, Bottom):
                return vals[-1]
            return acc
        if isinstance(expr.op, ast.And):
            for v in vals:
                t = v.truthiness()
                if t is False:
                    return v
            acc = BOTTOM
            for v in vals:
                t = v.truthiness()
                if t is True:
                    continue
                acc = join(acc, v) if not isinstance(acc, Bottom) else v
            return vals[-1] if isinstance(acc, Bottom) else acc

    if isinstance(expr, ast.Compare):
        return _eval_compare(expr, env)

    if isinstance(expr, ast.IfExp):
        test_val = evaluate_expr(expr.test, env)
        t = test_val.truthiness()
        if t is True:
            return evaluate_expr(expr.body, env)
        if t is False:
            return evaluate_expr(expr.orelse, env)
        return join(evaluate_expr(expr.body, env), evaluate_expr(expr.orelse, env))

    if isinstance(expr, ast.Call):
        fn_name = _dotted_name(expr.func)
        if fn_name in _TOP_CALL_NAMES:
            return Top(fn_name)
        if isinstance(expr.func, ast.Attribute) and expr.func.attr == "get":
            # Conservatively widen untyped dict.get / os.environ.get to Top
            return Top("dict.get")
        if fn_name == "bool" and len(expr.args) == 1 and not expr.keywords:
            arg_val = evaluate_expr(expr.args[0], env)
            t = arg_val.truthiness()
            if t is not None:
                return Const(t)
            return Top("bool_cast")
        if fn_name == "str" and len(expr.args) == 1 and not expr.keywords:
            arg_val = evaluate_expr(expr.args[0], env)
            if isinstance(arg_val, Const):
                return from_constant(str(arg_val.value))
        return Top(f"call:{fn_name or 'expr'}")

    return _literal_from_ast(expr)


def _eval_compare(expr: ast.Compare, env: dict[str, LatticeValue]) -> LatticeValue:
    if len(expr.ops) != 1 or len(expr.comparators) != 1:
        return Top("chained_compare")
    left = evaluate_expr(expr.left, env)
    right = evaluate_expr(expr.comparators[0], env)
    op = expr.ops[0]

    def _cmp_pair(lv: Any, rv: Any) -> bool | None:
        if isinstance(op, ast.Eq):
            return lv == rv
        if isinstance(op, ast.NotEq):
            return lv != rv
        if isinstance(op, ast.Is):
            return lv is rv
        if isinstance(op, ast.IsNot):
            return lv is not rv
        if isinstance(op, ast.In):
            try:
                return lv in rv
            except TypeError:
                return None
        if isinstance(op, ast.NotIn):
            try:
                return lv not in rv
            except TypeError:
                return None
        if isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
            try:
                if isinstance(op, ast.Lt):
                    return bool(lv < rv)
                if isinstance(op, ast.LtE):
                    return bool(lv <= rv)
                if isinstance(op, ast.Gt):
                    return bool(lv > rv)
                return bool(lv >= rv)
            except TypeError:
                return None
        return None

    def _to_vals(v: LatticeValue) -> list[Any] | None:
        if isinstance(v, Const):
            return [v.value]
        if isinstance(v, EmptyOrNone):
            return [None, ""] if isinstance(op, (ast.Eq, ast.NotEq)) else [None]
        if isinstance(v, FiniteSet):
            return list(v.values)
        return None

    # Special case: `x is None` / `x is not None`
    if isinstance(op, (ast.Is, ast.IsNot)):
        if isinstance(right, EmptyOrNone) and isinstance(expr.comparators[0], ast.Constant) and expr.comparators[0].value is None:
            if isinstance(left, EmptyOrNone):
                return Const(isinstance(op, ast.Is))
            if isinstance(left, Const):
                return Const(isinstance(op, ast.IsNot))
            if isinstance(left, FiniteSet) and None not in left.values:
                return Const(isinstance(op, ast.IsNot))

    l_vals = _to_vals(left)
    r_vals = _to_vals(right)
    if l_vals is None or r_vals is None:
        return Top("compare_top")

    outcomes: set[bool] = set()
    for lv in l_vals:
        for rv in r_vals:
            res = _cmp_pair(lv, rv)
            if res is None:
                return Top("compare_type_err")
            outcomes.add(res)
    if len(outcomes) == 1:
        return Const(next(iter(outcomes)))
    return FiniteSet(frozenset(outcomes))


def _abstract_local_env(fn: FunctionInfo, incoming: dict[str, LatticeValue]) -> dict[str, LatticeValue]:
    """Compute an abstract environment for top-level statements in a function."""
    env: dict[str, LatticeValue] = {}
    for p in fn.params:
        if p.kind in ("vararg", "kwarg"):
            env[p.name] = Top(p.kind)
        elif p.name in incoming:
            env[p.name] = incoming[p.name]
        elif p.has_default:
            env[p.name] = p.default_lattice
        else:
            env[p.name] = Top(f"param:{p.name}")

    # Linear scan of top-level assignments (handles wrapper prep like `cat_arg = catalog_dir or None`)
    for stmt in fn.node.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            tgt = stmt.targets[0].id
            env[tgt] = evaluate_expr(stmt.value, env)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            env[stmt.target.id] = evaluate_expr(stmt.value, env)
        elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith)):
            # Conservatively widen any variables assigned or mutated inside control flow
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Assign):
                    for t in sub.targets:
                        if isinstance(t, ast.Name) and t.id in env:
                            env[t.id] = join(env[t.id], evaluate_expr(sub.value, env))
                elif isinstance(sub, ast.AugAssign) and isinstance(sub.target, ast.Name) and sub.target.id in env:
                    env[sub.target.id] = Top("augmented")
                elif (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr in ("append", "extend", "insert", "update", "add", "setdefault")
                    and isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id in env
                ):
                    env[sub.func.value.id] = Top("mutated_collection")
    return env


@dataclass(frozen=True)
class WrapperFinding:
    """Finding emitted by parameter-lattice propagation."""

    kind: Literal["shadowed_param", "wrapper_pinned_dead_branch", "ignored_param"]
    reachability: Reachability
    wrapper_fqname: str
    wrapper_name: str
    callee_fqname: str | None
    param_name: str | None
    pinned_value: str | None
    file_path: Path
    line: int
    message: str


@dataclass
class LatticeAnalysisResult:
    """Result of bounded wrapper-to-engine lattice propagation."""

    call_envs: dict[str, dict[str, LatticeValue]] = field(default_factory=dict)
    wrapper_envs: dict[tuple[str, str], dict[str, LatticeValue]] = field(default_factory=dict)
    dead_branches: dict[tuple[str, int], str] = field(default_factory=dict)
    findings: list[WrapperFinding] = field(default_factory=list)
    wrapper_callees: dict[str, set[str]] = field(default_factory=dict)


def _bind_call_arguments(
    caller_env: dict[str, LatticeValue],
    call: CallSite,
    callee: FunctionInfo,
    *,
    include_callee_defaults: bool = True,
) -> tuple[dict[str, LatticeValue], set[str]]:
    bound: dict[str, LatticeValue] = {}
    explicitly_passed: set[str] = set()
    pos_params = [p for p in callee.params if p.kind in ("posonly", "pos_or_kw")]
    kw_params = {p.name: p for p in callee.params if p.kind in ("pos_or_kw", "kwonly")}
    has_vararg = any(p.kind == "vararg" for p in callee.params)
    has_kwarg = any(p.kind == "kwarg" for p in callee.params)

    for i, arg_expr in enumerate(call.pos_args):
        if i < len(pos_params):
            pname = pos_params[i].name
            bound[pname] = evaluate_expr(arg_expr, caller_env)
            explicitly_passed.add(pname)

    for kw_name, kw_expr in call.kw_args.items():
        if kw_name in kw_params:
            bound[kw_name] = evaluate_expr(kw_expr, caller_env)
            explicitly_passed.add(kw_name)

    # Conservative widening when *args or **kwargs are present at call site or callee
    if call.has_star_args or has_vararg:
        for p in pos_params:
            if p.name not in bound:
                bound[p.name] = Top("star_args")
    if call.has_double_star_kwargs or has_kwarg:
        for p in callee.params:
            if p.kind in ("pos_or_kw", "kwonly"):
                if call.has_double_star_kwargs and p.name not in call.kw_args:
                    bound[p.name] = Top("double_star_kwargs")
                    explicitly_passed.discard(p.name)
                elif has_kwarg and p.name not in bound:
                    bound[p.name] = Top("callee_kwargs")

    for p in callee.params:
        if p.name not in bound:
            if include_callee_defaults and p.has_default:
                bound[p.name] = p.default_lattice
            else:
                bound[p.name] = Top(f"unbound:{p.name}")

    return bound, explicitly_passed


def _check_unused_wrapper_params(fn: FunctionInfo, findings: list[WrapperFinding]) -> None:
    """Flag wrapper parameters that are declared on an entrypoint but never read."""
    for p in fn.params:
        if p.name in ("self", "cls") or p.name.startswith("_") or p.kind in ("vararg", "kwarg"):
            continue
        if p.name not in fn.used_names:
            findings.append(
                WrapperFinding(
                    kind="shadowed_param",
                    reachability="ProvablyWrapperDead",
                    wrapper_fqname=fn.fqname,
                    wrapper_name=fn.surface_name or fn.qualname,
                    callee_fqname=None,
                    param_name=p.name,
                    pinned_value=None,
                    file_path=fn.file_path,
                    line=fn.line,
                    message=(
                        f"Wrapper {fn.surface_name or fn.qualname!r} declares parameter "
                        f"{p.name!r} which is never read or forwarded"
                    ),
                )
            )


def _check_dead_branches_under_env(
    wrapper: FunctionInfo,
    callee: FunctionInfo,
    env: dict[str, LatticeValue],
    pinned_param_names: set[str],
    result: LatticeAnalysisResult,
    seen_findings: set[tuple[str, str, int, str]],
) -> None:
    """Detect callee branches provably unreachable under wrapper-pinned constants."""
    if not pinned_param_names:
        return
    for node in ast.walk(callee.node):
        if not isinstance(node, ast.If):
            continue
        names_in_test = {n.id for n in ast.walk(node.test) if isinstance(n, ast.Name)}
        if not (names_in_test & pinned_param_names):
            continue
        cond_val = evaluate_expr(node.test, env)
        truth = cond_val.truthiness()
        if truth is None:
            continue

        dead_line = node.orelse[0].lineno if (truth is True and node.orelse) else node.lineno
        if truth is False:
            dead_line = node.body[0].lineno if node.body else node.lineno

        key = (wrapper.fqname, callee.fqname, dead_line, "dead_branch")
        if key in seen_findings:
            continue
        seen_findings.add(key)

        result.dead_branches[(callee.fqname, dead_line)] = wrapper.surface_name or wrapper.qualname
        pinned_summary = ", ".join(
            f"{n}={env[n]!r}"
            for n in sorted(names_in_test & pinned_param_names)
            if n in env and not isinstance(env[n], Top)
        )
        arm = "else-branch" if truth is True else "then-branch"
        result.findings.append(
            WrapperFinding(
                kind="wrapper_pinned_dead_branch",
                reachability="ProvablyWrapperDead",
                wrapper_fqname=wrapper.fqname,
                wrapper_name=wrapper.surface_name or wrapper.qualname,
                callee_fqname=callee.fqname,
                param_name=None,
                pinned_value=pinned_summary,
                file_path=callee.file_path,
                line=dead_line,
                message=(
                    f"{arm} in {callee.qualname} (line {dead_line}) is ProvablyWrapperDead "
                    f"when called from {wrapper.surface_name or wrapper.qualname} ({pinned_summary})"
                ),
            )
        )


def propagate_parameter_lattice(
    index: CodebaseIndex,
    *,
    max_depth: int = MAX_CALL_DEPTH,
) -> LatticeAnalysisResult:
    """Propagate parameter lattice values from MCP/CLI wrappers into engine callees."""
    result = LatticeAnalysisResult()
    seen_findings: set[tuple[str, str, int, str]] = set()

    entrypoints = [
        fn
        for fn in index.functions.values()
        if not fn.is_test and fn.surface_kind in ("mcp", "cli", "both")
    ]
    entrypoints.sort(key=lambda f: f.fqname)

    for wrapper in entrypoints:
        _check_unused_wrapper_params(wrapper, result.findings)
        init_env: dict[str, LatticeValue] = {}
        for p in wrapper.params:
            init_env[p.name] = Top(f"caller_param:{p.name}")
        wrapper_env = _abstract_local_env(wrapper, init_env)
        result.wrapper_callees.setdefault(wrapper.fqname, set())

        # BFS bounded propagation from this entrypoint; only recurse deep when pinned values exist
        worklist: list[tuple[FunctionInfo, dict[str, LatticeValue], set[str], int]] = [
            (wrapper, wrapper_env, set(), 0)
        ]
        visited_states: set[tuple[str, tuple[tuple[str, str], ...]]] = set()

        while worklist:
            cur_fn, cur_env, cur_pinned, depth = worklist.pop(0)
            if depth >= max_depth:
                continue
            for call in cur_fn.call_sites:
                if call.callee_fqname is None:
                    continue
                callee = index.functions.get(call.callee_fqname)
                if callee is None or callee.is_test:
                    continue

                result.wrapper_callees[wrapper.fqname].add(callee.fqname)
                is_direct_wrapper_edge = cur_fn.surface_kind in ("mcp", "cli", "both")
                callee_incoming, explicit_args = _bind_call_arguments(
                    cur_env,
                    call,
                    callee,
                    include_callee_defaults=is_direct_wrapper_edge,
                )

                # Track parameters actually pinned by wrapper constants (explicitly passed != Top,
                # or defaulted on direct wrapper->engine call when wrapper omitted an optional param)
                pinned_in_callee = {
                    k
                    for k, v in callee_incoming.items()
                    if not isinstance(v, Top)
                    and (k in explicit_args or (is_direct_wrapper_edge and k in cur_pinned))
                }
                # On direct wrapper->engine call, explicit constant args are pinned!
                for k in explicit_args:
                    if k in callee_incoming and not isinstance(callee_incoming[k], Top):
                        pinned_in_callee.add(k)

                # Detect wrapper shadowing: a parameter declared on cur_fn with the same
                # name as a callee parameter, yet never read in cur_fn and shadowed by a constant!
                cur_param_names = {p.name for p in cur_fn.params}
                for kw_name, kw_expr in call.kw_args.items():
                    if kw_name in cur_param_names and kw_name not in cur_fn.used_names:
                        expr_names = {n.id for n in ast.walk(kw_expr) if isinstance(n, ast.Name)}
                        val = evaluate_expr(kw_expr, cur_env)
                        if kw_name not in expr_names and not isinstance(val, Top):
                            fkey = (wrapper.fqname, callee.fqname, call.line, f"shadow:{kw_name}")
                            if fkey not in seen_findings:
                                seen_findings.add(fkey)
                                result.findings.append(
                                    WrapperFinding(
                                        kind="shadowed_param",
                                        reachability="ProvablyWrapperDead",
                                        wrapper_fqname=wrapper.fqname,
                                        wrapper_name=wrapper.surface_name or wrapper.qualname,
                                        callee_fqname=callee.fqname,
                                        param_name=kw_name,
                                        pinned_value=repr(val),
                                        file_path=cur_fn.file_path,
                                        line=call.line,
                                        message=(
                                            f"Parameter {kw_name!r} on {cur_fn.qualname} is "
                                            f"shadowed by pinned {val!r} in call to {callee.qualname}"
                                        ),
                                    )
                                )

                callee_env = _abstract_local_env(callee, callee_incoming)
                # Always record wrapper->callee env (even when callee_incoming is Top/unpinned)
                # so mixed pinned+unpinned callers don't falsely report ProvablyWrapperDead.
                result.wrapper_envs[(wrapper.fqname, callee.fqname)] = callee_env

                if callee.fqname not in result.call_envs:
                    result.call_envs[callee.fqname] = dict(callee_env)
                else:
                    merged: dict[str, LatticeValue] = {}
                    prev = result.call_envs[callee.fqname]
                    for k in set(prev) | set(callee_env):
                        merged[k] = join(prev.get(k, BOTTOM), callee_env.get(k, BOTTOM))
                    result.call_envs[callee.fqname] = merged

                if pinned_in_callee:
                    callee_mod = index.modules.get(callee.module)
                    is_exported_lib = (
                        (
                            callee_mod is not None
                            and callee.qualname in callee_mod.exports
                            and callee.surface_kind == "internal"
                        )
                        or (
                            callee.fqname in index.package_exports
                            and callee.surface_kind == "internal"
                        )
                    )
                    if not is_exported_lib:
                        _check_dead_branches_under_env(
                            wrapper, callee, callee_env, pinned_in_callee, result, seen_findings
                        )

                if callee.surface_kind != "internal" or pinned_in_callee:
                    pinned_sig = tuple(
                        sorted(
                            (k, repr(callee_incoming[k]))
                            for k in pinned_in_callee
                            if k in callee_incoming
                        )
                    )
                    state_sig = (callee.fqname, pinned_sig)
                    if state_sig not in visited_states:
                        visited_states.add(state_sig)
                        worklist.append((callee, callee_env, pinned_in_callee, depth + 1))

    # Filter out wrapper_pinned_dead_branch findings when another caller (another wrapper
    # or a transitive non-wrapper production caller / exported library function) reaches that callee.
    non_wrapper_reachable: set[str] = set()
    nw_queue: list[str] = []
    reachable_from_wrappers = {
        c for callees in result.wrapper_callees.values() for c in callees
    } | {w.fqname for w in entrypoints}
    for fn in index.functions.values():
        if fn.is_test:
            continue
        f_mod = index.modules.get(fn.module)
        is_exported = (
            f_mod is not None
            and fn.qualname in f_mod.exports
            and fn.surface_kind == "internal"
        ) or fn.fqname in index.package_exports
        if is_exported:
            non_wrapper_reachable.add(fn.fqname)
            nw_queue.append(fn.fqname)
        if fn.fqname not in reachable_from_wrappers:
            for c in fn.call_sites:
                if c.callee_fqname and c.callee_fqname not in non_wrapper_reachable:
                    non_wrapper_reachable.add(c.callee_fqname)
                    nw_queue.append(c.callee_fqname)
    while nw_queue:
        cur_fq = nw_queue.pop(0)
        cur_item = index.functions.get(cur_fq)
        if cur_item is None:
            continue
        for c in cur_item.call_sites:
            if c.callee_fqname and c.callee_fqname not in non_wrapper_reachable:
                non_wrapper_reachable.add(c.callee_fqname)
                nw_queue.append(c.callee_fqname)

    envs_by_callee: dict[str, list[dict[str, LatticeValue]]] = {}
    for (_w_fq, c_fq), env in result.wrapper_envs.items():
        envs_by_callee.setdefault(c_fq, []).append(env)

    if result.findings:
        filtered: list[WrapperFinding] = []
        for f in result.findings:
            if f.kind == "wrapper_pinned_dead_branch" and f.callee_fqname:
                if f.callee_fqname in non_wrapper_reachable:
                    continue
                callee_fn = index.functions.get(f.callee_fqname)
                callee_envs = envs_by_callee.get(f.callee_fqname, [])
                if callee_fn is not None and len(callee_envs) > 1:
                    # Check if ANY wrapper env leaves that branch reachable (truthiness != opposite)
                    node_at_line = next(
                        (
                            n
                            for n in ast.walk(callee_fn.node)
                            if isinstance(n, ast.If)
                            and (
                                n.lineno == f.line
                                or (n.body and n.body[0].lineno == f.line)
                                or (n.orelse and n.orelse[0].lineno == f.line)
                            )
                        ),
                        None,
                    )
                    if node_at_line is not None:
                        is_else = bool(
                            node_at_line.orelse and node_at_line.orelse[0].lineno == f.line
                        )
                        dead_across_all = True
                        for env in callee_envs:
                            t = evaluate_expr(node_at_line.test, env).truthiness()
                            arm_live = (
                                True
                                if t is None
                                else ((not t) if is_else else t)
                            )
                            if arm_live:
                                dead_across_all = False
                                break
                        if not dead_across_all:
                            continue
            filtered.append(f)
        result.findings = filtered

    return result


__all__ = [
    "BOTTOM",
    "EMPTY_OR_NONE",
    "MAX_CALL_DEPTH",
    "MAX_FINITE_SET_SIZE",
    "TOP",
    "Bottom",
    "CallSite",
    "CodebaseIndex",
    "Const",
    "DecoratorInfo",
    "EmptyOrNone",
    "FiniteSet",
    "FunctionInfo",
    "LatticeAnalysisResult",
    "LatticeValue",
    "ModuleInfo",
    "ParamSpec",
    "Reachability",
    "Top",
    "WrapperFinding",
    "evaluate_expr",
    "from_constant",
    "index_codebase",
    "join",
    "meet",
    "propagate_parameter_lattice",
]
