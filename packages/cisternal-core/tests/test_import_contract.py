"""Import-contract tests for cisternal-core: stdlib-only core and Python 3.9+ isolation."""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
PKG_DIR = SRC_DIR / "cisternal_core"

# Files that legitimately perform lazy optional-dependency imports inside functions.
OPTIONAL_BACKEND_FILES = {
    "compare/numpy_backend.py",
    "compare/stats_backend.py",
}


def _top_level_imported_roots(source: str) -> set[str]:
    """Return all top-level (module-scope) imported root package names."""
    roots: set[str] = set()
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                roots.add("<relative>")
            elif node.module:
                roots.add(node.module.split(".")[0])
    return roots


def _all_imported_roots(source: str) -> set[str]:
    """Return every imported root package name anywhere in *source*."""
    roots: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                roots.add("<relative>")
            elif node.module:
                roots.add(node.module.split(".")[0])
    return roots


def _check_package_imports(pkg_dir: Path) -> list[str]:
    violations: list[str] = []
    allowed_non_stdlib = {"cisternal_core"}
    stdlib = set(sys.stdlib_module_names)
    for path in sorted(pkg_dir.rglob("*.py")):
        rel = path.relative_to(pkg_dir).as_posix()
        src = path.read_text(encoding="utf-8")
        # Module-scope imports in EVERY file must be stdlib (or cisternal_core).
        top_roots = _top_level_imported_roots(src) - allowed_non_stdlib - {"<relative>"}
        bad_top = top_roots - stdlib
        if bad_top:
            violations.append(f"{rel} has non-stdlib module-level imports: {sorted(bad_top)}")
        if rel not in OPTIONAL_BACKEND_FILES:
            all_roots = _all_imported_roots(src) - allowed_non_stdlib - {"<relative>"}
            bad_all = all_roots - stdlib
            if bad_all:
                violations.append(f"{rel} has non-stdlib imports: {sorted(bad_all)}")
        else:
            extra_allowed = {"numpy"} if rel.endswith("numpy_backend.py") else {"numpy", "scipy"}
            all_roots = _all_imported_roots(src) - allowed_non_stdlib - extra_allowed - {"<relative>"}
            bad_all = all_roots - stdlib
            if bad_all:
                violations.append(f"{rel} has disallowed imports: {sorted(bad_all)}")
        # Never import xtrax, bathos, jax, torch, fastmcp, cyclopts, pyyaml, opentelemetry.
        forbidden = {"xtrax", "bathos", "jax", "jaxlib", "torch", "fastmcp", "cyclopts", "yaml", "opentelemetry"}
        hit = (_all_imported_roots(src)) & forbidden
        if hit:
            violations.append(f"{rel} imports forbidden packages: {sorted(hit)}")
    return violations


def test_core_imports_only_stdlib() -> None:
    violations = _check_package_imports(PKG_DIR)
    assert violations == [], violations


def test_negative_control_planted_numpy_or_jax_fails_contract(tmp_path: Path) -> None:
    for bad_import in ("import numpy as np\n", "import jax\n", "import xtrax\n"):
        fake_pkg = tmp_path / bad_import.split()[1] / "cisternal_core"
        fake_pkg.mkdir(parents=True)
        (fake_pkg / "__init__.py").write_text(bad_import, encoding="utf-8")
        violations = _check_package_imports(fake_pkg)
        assert violations, f"Planted {bad_import!r} should have failed import contract"


def _run_isolated(python_bin: str, code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [python_bin, "-I", "-c", code, str(SRC_DIR)],
        capture_output=True,
        text=True,
        check=False,
    )


_ISOLATED_SMOKE = r"""
import sys, tempfile
from pathlib import Path

sys.path.insert(0, sys.argv[1])

for forbidden in ("numpy", "scipy", "jax", "torch", "xtrax", "bathos"):
    assert forbidden not in sys.modules

import cisternal_core
from cisternal_core import pack, probe, schemas, compare

stdlib_names = getattr(sys, "stdlib_module_names", None)
if stdlib_names is not None:
    for mod_name in list(sys.modules):
        root = mod_name.split(".")[0]
        assert root in ("cisternal_core", "__main__", "builtins", "__future__") or root in stdlib_names, (
            f"unexpected non-stdlib module loaded: {mod_name}"
        )
else:
    for forbidden in ("numpy", "scipy", "jax", "torch", "xtrax", "bathos", "yaml", "cyclopts", "fastmcp"):
        assert forbidden not in sys.modules

with tempfile.TemporaryDirectory() as td:
    unit = Path(td) / "u"
    unit.mkdir()
    (unit / "a.txt").write_text("hello\n", encoding="utf-8")
    rec = pack.write_unit_record(unit, input_digest="in-1", run_id="run-1")
    assert pack.unit_content_digest(unit) == rec["content_digest"]

r = probe.ProbeRecord(probe_id="p1", stage=0, n_atoms=10, platform="cpu", git_sha="abc1234")
assert r.contract_version == "3.0"
assert r.probe_contract_version == "3.0"
assert probe.CONTRACT_VERSION == "3.0"
assert probe.probe_contract_version == "3.0"
probe.assert_claim_supported([r], probe.ClaimClass.STRUCTURAL)

for name in schemas.SCHEMA_NAMES:
    doc = schemas.load_schema(name)
    assert "$schema" in doc

try:
    compare.compare_bitwise([1.0], [1.0])
except ImportError as exc:
    assert "cisternal-core[numpy]" in str(exc), str(exc)
else:
    raise AssertionError("Expected ImportError when numpy is unavailable")

print("ok")
"""


def test_isolated_python_current_imports_zero_non_stdlib_and_runs_core() -> None:
    base_py = os.path.realpath(sys.executable)
    proc = _run_isolated(base_py, _ISOLATED_SMOKE)
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert proc.stdout.strip() == "ok"


def test_isolated_python39_runs_core_with_zero_non_stdlib() -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv not found")
    find = subprocess.run([uv, "python", "find", "3.9"], capture_output=True, text=True, check=False)
    py39 = find.stdout.strip()
    if find.returncode != 0 or not py39 or not Path(py39).is_file():
        pytest.skip("Python 3.9 interpreter not installed")
    proc = _run_isolated(py39, _ISOLATED_SMOKE)
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert proc.stdout.strip() == "ok"
