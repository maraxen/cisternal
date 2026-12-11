"""Stdlib-only AST linter to detect bare process-CWD usage in MCP tools."""

from __future__ import annotations

import ast
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

_PATHLIB_CLASSES = frozenset({"Path", "PosixPath", "WindowsPath"})
_DOT_STRINGS = frozenset({"", ".", "./", ".\\"})
_DEFAULT_ALLOWED_FUNCTIONS = frozenset({"_resolve_project_root", "resolve_workspace_root"})


@dataclass(frozen=True)
class CwdViolation:
    """Single bare-CWD or forbidden-helper violation reported by ``audit_mcp_cwd_usage``."""

    path: Path
    line: int
    col: int
    function_name: str
    pattern: str


def _is_dot_or_empty_call(args: list[ast.expr], keywords: list[ast.keyword]) -> bool:
    if keywords:
        return False
    if len(args) == 0:
        return True
    if len(args) == 1:
        arg0 = args[0]
        if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
            return arg0.value.strip() in _DOT_STRINGS
    return False


class _CwdAstVisitor(ast.NodeVisitor):
    """Lexically scope-aware AST visitor for bare CWD and helper usage."""

    def __init__(
        self,
        *,
        path: Path,
        allowed_functions: Collection[str],
        flag_dot_paths: bool,
        forbidden_zero_arg_helpers: Collection[str],
    ) -> None:
        self._path = path
        self._allowed = frozenset(allowed_functions)
        self._flag_dot_paths = flag_dot_paths
        self._forbidden = frozenset(forbidden_zero_arg_helpers)
        self._env_stack: list[dict[str, str]] = [{}]
        self._scope_names: list[str] = []
        self.violations: list[CwdViolation] = []

    def _bind(self, name: str, tag: str) -> None:
        self._env_stack[-1][name] = tag

    def _lookup(self, name: str) -> str | None:
        for env in reversed(self._env_stack):
            if name in env:
                return env[name]
        if name in self._forbidden:
            return f"forbidden:{name}"
        return None

    def _current_function_name(self) -> str:
        if not self._scope_names:
            return "<module>"
        return ".".join(self._scope_names)

    def _record(self, node: ast.AST, pattern: str) -> None:
        self.violations.append(
            CwdViolation(
                path=self._path,
                line=getattr(node, "lineno", 0),
                col=getattr(node, "col_offset", 0),
                function_name=self._current_function_name(),
                pattern=pattern,
            )
        )

    def _register_import(self, node: ast.Import) -> None:
        for alias in node.names:
            bound = alias.asname or alias.name.split(".")[0]
            if alias.name == "pathlib":
                self._bind(bound, "pathlib")
            elif alias.name == "os":
                self._bind(bound, "os")
            elif alias.name == "os.path":
                if alias.asname:
                    self._bind(alias.asname, "os.path")
                else:
                    self._bind("os", "os")

    def _register_import_from(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        for alias in node.names:
            if alias.name == "*":
                if mod == "pathlib":
                    for cls_name in _PATHLIB_CLASSES:
                        self._bind(cls_name, "pathlib.Path")
                elif mod == "os":
                    self._bind("getcwd", "os.getcwd")
                    self._bind("getcwdb", "os.getcwd")
                    self._bind("path", "os.path")
                elif mod == "os.path":
                    self._bind("abspath", "os.path.abspath")
                    self._bind("realpath", "os.path.abspath")
                continue

            bound = alias.asname or alias.name
            if mod == "pathlib" and alias.name in _PATHLIB_CLASSES:
                self._bind(bound, "pathlib.Path")
            elif mod == "os" and alias.name in ("getcwd", "getcwdb"):
                self._bind(bound, "os.getcwd")
            elif mod == "os" and alias.name == "path":
                self._bind(bound, "os.path")
            elif mod == "os.path" and alias.name in ("abspath", "realpath"):
                self._bind(bound, "os.path.abspath")
            elif alias.name in self._forbidden:
                self._bind(bound, f"forbidden:{alias.name}")

    def _resolve_expr_tag(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return self._lookup(node.id)

        if isinstance(node, ast.Attribute):
            base = self._resolve_expr_tag(node.value)
            if base == "pathlib" and node.attr in _PATHLIB_CLASSES:
                return "pathlib.Path"
            if base in ("pathlib.Path", "pathlib.dot_instance", "pathlib.instance") and (
                node.attr == "cwd"
            ):
                return "pathlib.Path.cwd"
            if base == "os" and node.attr in ("getcwd", "getcwdb"):
                return "os.getcwd"
            if base == "os" and node.attr == "path":
                return "os.path"
            if base == "os.path" and node.attr in ("abspath", "realpath"):
                return "os.path.abspath"
            return None

        if isinstance(node, ast.Call):
            fn_tag = self._resolve_expr_tag(node.func)
            if fn_tag == "pathlib.Path":
                if _is_dot_or_empty_call(node.args, node.keywords):
                    return "pathlib.dot_instance"
                return "pathlib.instance"
            return None

        return None

    def pre_scan_module(self, module: ast.Module) -> None:
        """Populate module-level imports and aliases before visiting bodies."""
        for stmt in module.body:
            if isinstance(stmt, ast.Import):
                self._register_import(stmt)
            elif isinstance(stmt, ast.ImportFrom):
                self._register_import_from(stmt)
        for stmt in module.body:
            if isinstance(stmt, ast.Assign):
                tag = self._resolve_expr_tag(stmt.value)
                if tag is not None:
                    for target in stmt.targets:
                        if isinstance(target, ast.Name):
                            self._bind(target.id, tag)
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                tag = self._resolve_expr_tag(stmt.value)
                if tag is not None and isinstance(stmt.target, ast.Name):
                    self._bind(stmt.target.id, tag)

    def visit_Import(self, node: ast.Import) -> None:
        self._register_import(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self._register_import_from(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        tag = self._resolve_expr_tag(node.value)
        if tag is not None:
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self._bind(target.id, tag)
        for target in node.targets:
            if not isinstance(target, ast.Name):
                self.visit(target)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self.visit(node.value)
            tag = self._resolve_expr_tag(node.value)
            if tag is not None and isinstance(node.target, ast.Name):
                self._bind(node.target.id, tag)
        if node.annotation is not None:
            self.visit(node.annotation)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        is_top_level = len(self._scope_names) == 0
        if is_top_level and node.name in self._allowed:
            return

        for dec in node.decorator_list:
            self.visit(dec)
        for default in node.args.defaults:
            self.visit(default)
        for kw_default in node.args.kw_defaults:
            if kw_default is not None:
                self.visit(kw_default)
        if node.returns is not None:
            self.visit(node.returns)

        self._bind(node.name, "user_defined")
        self._scope_names.append(node.name)
        self._env_stack.append({})
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._env_stack.pop()
            self._scope_names.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw)

        self._bind(node.name, "user_defined")
        self._scope_names.append(node.name)
        self._env_stack.append({})
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._env_stack.pop()
            self._scope_names.pop()

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in node.args.defaults:
            self.visit(default)
        for kw_default in node.args.kw_defaults:
            if kw_default is not None:
                self.visit(kw_default)

        self._scope_names.append("<lambda>")
        self._env_stack.append({})
        try:
            self.visit(node.body)
        finally:
            self._env_stack.pop()
            self._scope_names.pop()

    def visit_Call(self, node: ast.Call) -> None:
        func_tag = self._resolve_expr_tag(node.func)
        if func_tag == "pathlib.Path.cwd":
            self._record(node, ast.unparse(node))
        elif func_tag == "os.getcwd":
            self._record(node, ast.unparse(node))
        elif self._flag_dot_paths and (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in ("resolve", "absolute")
            and self._resolve_expr_tag(node.func.value) == "pathlib.dot_instance"
        ):
            self._record(node, ast.unparse(node))
        elif (
            self._flag_dot_paths
            and func_tag == "os.path.abspath"
            and len(node.args) == 1
            and not node.keywords
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value.strip() in _DOT_STRINGS
        ):
            self._record(node, ast.unparse(node))

        if (
            self._forbidden
            and not node.args
            and not node.keywords
            and (
                (func_tag is not None and func_tag.startswith("forbidden:"))
                or (isinstance(node.func, ast.Attribute) and node.func.attr in self._forbidden)
            )
        ):
            self._record(node, ast.unparse(node))

        self.generic_visit(node)


def _collect_python_files(paths: Path | Sequence[Path]) -> list[Path]:
    raw_list = [paths] if isinstance(paths, (Path, str)) else list(paths)
    files: list[Path] = []
    for item in raw_list:
        p = Path(item)
        if not p.exists():
            p.stat()
        if p.is_dir():
            files.extend(sorted(p.rglob("*.py")))
        elif p.is_file():
            files.append(p)
        else:
            p.stat()
    return files


def audit_mcp_cwd_usage(
    paths: Path | Sequence[Path],
    *,
    allowed_functions: Collection[str] = _DEFAULT_ALLOWED_FUNCTIONS,
    flag_dot_paths: bool = False,
    forbidden_zero_arg_helpers: Collection[str] = (),
) -> list[CwdViolation]:
    """Audit Python files for bare process-CWD calls and zero-arg discovery helpers.

    Raises ``OSError`` on missing/unreadable files and ``SyntaxError`` on invalid
    Python syntax.
    """
    violations: list[CwdViolation] = []
    for file_path in _collect_python_files(paths):
        source = file_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(file_path))
        visitor = _CwdAstVisitor(
            path=file_path,
            allowed_functions=allowed_functions,
            flag_dot_paths=flag_dot_paths,
            forbidden_zero_arg_helpers=forbidden_zero_arg_helpers,
        )
        visitor.pre_scan_module(tree)
        visitor.visit(tree)
        violations.extend(visitor.violations)
    return violations


__all__ = ["CwdViolation", "audit_mcp_cwd_usage"]
