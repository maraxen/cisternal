"""Tests for stdlib AST bare-CWD linter (cisternal.registration.cwd_lint)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from cisternal.registration.cwd_lint import CwdViolation, audit_mcp_cwd_usage


def _write_py(path: Path, code: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(code, encoding="utf-8")
    return path


class TestCwdLintDetection:
    def test_catches_direct_and_aliased_pathlib_and_os_calls(self, tmp_path: Path) -> None:
        target = _write_py(
            tmp_path / "tools.py",
            """
import os
import os as _os
import pathlib
import pathlib as pl
from os import getcwd as gc, getcwdb
from pathlib import Path, PosixPath, WindowsPath, Path as P

def tool_direct():
    a = Path.cwd()
    b = pathlib.Path.cwd()
    c = PosixPath.cwd()
    d = WindowsPath.cwd()
    e = Path().cwd()
    f = Path(".").cwd()
    g = os.getcwd()
    h = os.getcwdb()
    return (a, b, c, d, e, f, g, h)

async def async_tool_aliased():
    x = pl.Path.cwd()
    y = P.cwd()
    z = _os.getcwd()
    w = gc()
    v = getcwdb()
    P2 = pathlib.Path
    u = P2.cwd()
    g2 = os.getcwd
    t = g2()
    fn = Path.cwd
    s = fn()
    return (x, y, z, w, v, u, t, s)
""",
        )

        violations = audit_mcp_cwd_usage(target)
        assert all(isinstance(v, CwdViolation) for v in violations)
        assert [v.function_name for v in violations].count("tool_direct") == 8
        assert [v.function_name for v in violations].count("async_tool_aliased") == 8
        assert len(violations) == 16

    def test_catches_local_imports_class_module_defaults_and_lambdas(self, tmp_path: Path) -> None:
        target = _write_py(
            tmp_path / "scopes.py",
            """
from pathlib import Path

MODULE_CWD = Path.cwd()

def default_arg_tool(p=Path.cwd()):
    fn = lambda: Path.cwd()
    return p or fn()

class ToolHolder:
    CLASS_CWD = Path.cwd()

    def method_local_import(self):
        from os import getcwd as local_gc
        from pathlib import Path as LocalP
        return LocalP().cwd(), local_gc()
""",
        )
        violations = audit_mcp_cwd_usage(target)
        fn_names = [v.function_name for v in violations]
        assert "<module>" in fn_names
        assert "default_arg_tool.<lambda>" in fn_names
        assert "ToolHolder" in fn_names
        assert "ToolHolder.method_local_import" in fn_names
        assert len(violations) == 6

    def test_flag_dot_paths_and_safe_absolute_paths(self, tmp_path: Path) -> None:
        target = _write_py(
            tmp_path / "dots.py",
            """
import os
import os.path as op
from os.path import abspath as ap, realpath
from pathlib import Path

def dot_users():
    a = Path(".").resolve()
    b = Path("").resolve()
    c = Path().resolve()
    d = Path("./").absolute()
    e = Path().absolute()
    f = os.path.abspath(".")
    g = os.path.realpath("")
    h = op.abspath(".")
    i = ap("")
    j = realpath(".")
    p = Path(".")
    k = p.resolve()
    safe1 = Path("/abs/path").resolve()
    safe2 = os.path.abspath("/abs/path")
    return (a, b, c, d, e, f, g, h, i, j, k, safe1, safe2)
""",
        )
        assert audit_mcp_cwd_usage(target, flag_dot_paths=False) == []
        violations = audit_mcp_cwd_usage(target, flag_dot_paths=True)
        assert len(violations) == 11
        assert all("/abs/path" not in v.pattern for v in violations)

    def test_forbidden_zero_arg_helpers(self, tmp_path: Path) -> None:
        target = _write_py(
            tmp_path / "helpers.py",
            """
from bathos import config
from bathos.config import find_project_config, resolve_workspace as rw

def bad():
    a = find_project_config()
    b = rw()
    c = config.find_project_config()
    d = find_project_config("/explicit")
    e = rw(start_dir="/explicit")
    return (a, b, c, d, e)
""",
        )
        violations = audit_mcp_cwd_usage(
            target,
            forbidden_zero_arg_helpers=("find_project_config", "resolve_workspace"),
        )
        assert len(violations) == 3
        patterns = [v.pattern for v in violations]
        assert "find_project_config()" in patterns
        assert "rw()" in patterns
        assert "config.find_project_config()" in patterns

    def test_top_level_allowed_exempt_but_nested_bypass_caught(self, tmp_path: Path) -> None:
        target = _write_py(
            tmp_path / "exemptions.py",
            """
from pathlib import Path

def _resolve_project_root():
    return Path.cwd()

async def resolve_workspace_root():
    return Path.cwd()

def my_tool():
    def _resolve_project_root():
        return Path.cwd()
    return _resolve_project_root()

class Wrapper:
    def _resolve_project_root(self):
        return Path.cwd()
""",
        )
        violations = audit_mcp_cwd_usage(target)
        assert len(violations) == 2
        assert [v.function_name for v in violations] == [
            "my_tool._resolve_project_root",
            "Wrapper._resolve_project_root",
        ]

    def test_directory_glob_and_fail_closed_errors(self, tmp_path: Path) -> None:
        sub = tmp_path / "pkg"
        _write_py(
            sub / "a.py",
            "from pathlib import Path\ndef f(): return Path.cwd()\n",
        )
        _write_py(
            sub / "nested" / "b.py",
            "import os\ndef g(): return os.getcwd()\n",
        )
        violations = audit_mcp_cwd_usage(sub)
        assert len(violations) == 2
        assert {v.path.name for v in violations} == {"a.py", "b.py"}

        missing = tmp_path / "missing.py"
        with pytest.raises(OSError):
            audit_mcp_cwd_usage(missing)

        bad_syntax = _write_py(tmp_path / "bad.py", "def broken(:\n")
        with pytest.raises(SyntaxError):
            audit_mcp_cwd_usage(bad_syntax)

    def test_cwd_lint_is_fastmcp_and_telemetry_free(self) -> None:
        import ast
        import cisternal.registration.cwd_lint as cwd_lint_mod

        tree = ast.parse(Path(cwd_lint_mod.__file__).read_text(encoding="utf-8"))
        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module)
        assert imported_modules <= {
            "__future__",
            "ast",
            "collections.abc",
            "dataclasses",
            "pathlib",
            "typing",
        }

        code = "import sys; sys.modules['fastmcp'] = None; import cisternal.registration.cwd_lint"
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
