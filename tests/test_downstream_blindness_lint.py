"""Ecosystem S1 boundary gates: cisternal downstream-blindness AST & cisternal-core closure (261211 §6.2)."""

from __future__ import annotations

import ast
import re
import textwrap
import tomllib
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_CISTERNAL = _REPO_ROOT / "src" / "cisternal"
_CORE_ROOT = _REPO_ROOT / "packages" / "cisternal-core"

_FORBIDDEN_RE = re.compile(
    r"\b(bathos|bth|maraxiom|mrx|affigit|xtrax|ctxp|contemplex|xperiri|myxcel)\b",
    re.IGNORECASE,
)
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\b)|\d+")

_ALLOWED_LEGACY_SHIMS = frozenset(
    {
        "src/cisternal/adapters/_legacy_aliases.py",
        "src/cisternal/provenance/_wire_compat.py",
        "src/cisternal/telemetry/_legacy_env.py",
    }
)


def _subwords(text: str) -> str:
    out: list[str] = []
    for part in re.split(r"[^A-Za-z0-9]+", text):
        if not part:
            continue
        out.append(part)
        out.extend(_CAMEL_SPLIT_RE.findall(part))
    return " ".join(out)


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                ids.add(id(node.body[0].value))
    return ids


def find_downstream_violations(source: str, *, filename: str = "<string>") -> list[str]:
    """Return all AST downstream-blindness violations in *source*."""
    tree = ast.parse(source, filename=filename)
    doc_ids = _docstring_node_ids(tree)
    hits: list[str] = []

    def _check(lineno: int, kind: str, value: str) -> None:
        if _FORBIDDEN_RE.search(_subwords(value)):
            preview = value if len(value) <= 100 else value[:97] + "..."
            hits.append(f"{filename}:{lineno} [{kind}] {preview!r}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _check(node.lineno, "import", alias.name)
                if alias.asname:
                    _check(node.lineno, "import-as", alias.asname)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                _check(node.lineno, "importfrom", node.module)
            for alias in node.names:
                _check(node.lineno, "importfrom-name", alias.name)
                if alias.asname:
                    _check(node.lineno, "importfrom-as", alias.asname)
        elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            _check(node.lineno, "def", node.name)
        elif isinstance(node, ast.arg):
            _check(node.lineno, "arg", node.arg)
        elif isinstance(node, ast.Name):
            _check(node.lineno, "name", node.id)
        elif isinstance(node, ast.Attribute):
            _check(node.lineno, "attr", node.attr)
        elif isinstance(node, ast.keyword) and node.arg:
            _check(node.lineno, "kw", node.arg)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in doc_ids
        ):
            _check(node.lineno, "str", node.value)
    return hits


def test_cisternal_src_downstream_blindness() -> None:
    """§6.2 #2 / V1: zero downstream imports, identifiers, or string literals outside sunset shims."""
    violations: list[str] = []
    for py_path in sorted(_SRC_CISTERNAL.rglob("*.py")):
        rel = str(py_path.relative_to(_REPO_ROOT)).replace("\\", "/")
        if rel in _ALLOWED_LEGACY_SHIMS:
            continue
        violations.extend(
            find_downstream_violations(py_path.read_text(encoding="utf-8"), filename=rel)
        )
    assert violations == [], "Downstream leaks found:\n" + "\n".join(violations)


def test_allowed_legacy_shims_carry_sunset_notice() -> None:
    """Ensure only the 3 approved v0.1.x shim modules exist and carry a v0.2.0 sunset header."""
    for rel in sorted(_ALLOWED_LEGACY_SHIMS):
        p = _REPO_ROOT / rel
        assert p.is_file(), f"Missing allowlisted sunset shim {rel}"
        assert "v0.2.0" in p.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "snippet",
    [
        "import bathos.readback",
        "from maraxiom import pages",
        "class BathosHelper: pass",
        "def f(myxcel_version: str = ''): return myxcel_version",
        "X = 'BTH_LOG_DIR'",
        "Y = f'prefix/{ctxp_id}'",
        "import os as bathos",
        "BIG = '" + ("a " * 60) + "bathos'",
    ],
)
def test_downstream_lint_negative_controls(snippet: str) -> None:
    """Negative control: synthetic downstream references must be caught."""
    hits = find_downstream_violations(textwrap.dedent(snippet), filename="<control>")
    assert hits, f"Expected AST lint violation for {snippet!r}"


def test_downstream_lint_ignores_docstrings_and_comments() -> None:
    """Docstrings and comments remain allowed without false positives."""
    src = textwrap.dedent(
        '''
        """Module historically inspired by bathos/myxcel patterns."""
        # Historical note referencing contemplex/xperiri/maraxiom.
        def ok() -> str:
            """Docstring mentioning bathos is ignored."""
            return "cisternal"
        '''
    )
    assert find_downstream_violations(src) == []


def test_cisternal_core_stdlib_and_zero_sibling_imports() -> None:
    """§6.2 #1: cisternal-core declares dependencies=[] and imports no sibling packages."""
    pyproject = tomllib.loads((_CORE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"].get("dependencies") == []

    forbidden_pkgs = frozenset(
        {"cisternal", "bathos", "affigit", "affigit_core", "affigit_wire", "maraxiom", "xtrax", "contemplex", "xperiri", "myxcel"}
    )
    bad: list[str] = []
    for py_path in sorted((_CORE_ROOT / "src" / "cisternal_core").rglob("*.py")):
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    top = a.name.split(".", 1)[0]
                    if top in forbidden_pkgs:
                        bad.append(f"{py_path}:{node.lineno} import {a.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".", 1)[0]
                if top in forbidden_pkgs:
                    bad.append(f"{py_path}:{node.lineno} from {node.module}")
    assert bad == []
