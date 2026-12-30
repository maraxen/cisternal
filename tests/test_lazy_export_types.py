"""Lazily exported names carry their real types (debt 4245).

`cisternal/__init__.py` resolves most public names through a module-level
__getattr__, which a type checker cannot see. A TYPE_CHECKING block imports
each lazy name so consumers get its type. These tests keep that block in
step with the lazy table, check that `import cisternal` stays lazy, and run
ty on a typed consumer.
"""

from __future__ import annotations

import ast
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INIT = REPO_ROOT / "src" / "cisternal" / "__init__.py"
CONSUMER = Path(__file__).resolve().parent / "typing_consumer.py"

# Lazy names that __getattr__ resolves outside _M3_LAZY, as "module.attr".
SPECIAL_LAZY = {
    "wire": "cisternal.registration.wired.wire",
    "WiredRegistry": "cisternal.registration.wired.WiredRegistry",
    "shadow": "cisternal.shadow",
    "analysis": "cisternal.analysis",
}

# Modules that `import cisternal` must not load.
HEAVY = [
    "cisternal.shadow",
    "cisternal.analysis",
    "cisternal.export.claude",
    "cisternal.export.write",
    "cisternal.assets.spec",
    "cisternal.telemetry.codepath",
    "cisternal.registration.wired",
]


def _type_checking_imports() -> dict[str, str]:
    """{name: "module.attr"} for every `from X import Y as Y` under `if TYPE_CHECKING:`."""
    tree = ast.parse(INIT.read_text(encoding="utf-8"))
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING":
            for stmt in node.body:
                if not isinstance(stmt, ast.ImportFrom):
                    continue
                for alias in stmt.names:
                    assert alias.asname == alias.name, f"{alias.name}: use the `X as X` form"
                    found[alias.name] = f"{stmt.module}.{alias.name}"
    return found


def _expected_lazy() -> dict[str, str]:
    from cisternal import _M3_LAZY  # noqa: PLC0415

    expected = {name: f"{mod}.{attr}" for name, (mod, attr) in _M3_LAZY.items()}
    expected.update(SPECIAL_LAZY)
    return expected


def test_type_checking_block_names_every_lazy_export() -> None:
    assert set(_type_checking_imports()) == set(_expected_lazy())


def test_type_checking_block_imports_each_name_from_its_lazy_source() -> None:
    assert _type_checking_imports() == _expected_lazy()


def test_import_cisternal_loads_no_lazy_module_or_fastmcp() -> None:
    probe = (
        "import sys, cisternal\n"
        f"heavy = {HEAVY!r}\n"
        "print([m for m in sys.modules if m in heavy or m == 'fastmcp' or m.startswith('fastmcp.')])\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"


def test_typed_consumer_passes_ty() -> None:
    ty = shutil.which("ty")
    if ty is None:
        pytest.skip("ty is not installed")
    result = subprocess.run(
        [ty, "check", str(CONSUMER)], capture_output=True, text=True, cwd=REPO_ROOT
    )
    assert result.returncode == 0, result.stdout + result.stderr
