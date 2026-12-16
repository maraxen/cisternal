"""Tests for FR-4: deterministic codepath_manifest.json, git_sha staleness, and live Bathos audit."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from cisternal.analysis import (
    SCHEMA_VERSION,
    analyze_repo,
    audit_manifest_for_validate,
    check_manifest_staleness,
    write_manifest,
)

BATHOS_ROOT = Path("/home/marielle/projects/bathos")


def test_manifest_determinism_overrides_and_staleness(tmp_path: Path) -> None:
    """Verify deterministic schema, per-tool overrides, staleness rejection, and validate audit."""
    pkg = tmp_path / "src" / "samplepkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        """
[project]
name = "samplepkg"
version = "0.1.0"

[tool.cisternal.analysis.tools.sample_tool]
min_parent_calls = 42
expected_usage = "frequent"
""".lstrip(),
        encoding="utf-8",
    )
    (pkg / "engine.py").write_text(
        """
def resolve_db(read_only: bool = True):
    return None

def codepath(codepath_id: str, **kwargs) -> None:
    pass

def do_engine(flag: bool = False) -> dict:
    codepath("sample.engine.checked", guard_class="invariant")
    if not flag:
        return {"dead_for_wrapper": True}
    con = resolve_db(read_only=True)
    con.execute("UPDATE items SET x = 1")
    return {"ok": True}
""".lstrip(),
        encoding="utf-8",
    )
    (pkg / "mcp.py").write_text(
        """
import cisternal
from samplepkg.engine import do_engine

@cisternal.tool(registry="samplepkg")
async def sample_tool(unused_arg: str = "") -> dict:
    return do_engine(flag=True)
""".lstrip(),
        encoding="utf-8",
    )

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True
    ).stdout.strip()

    m1 = analyze_repo(tmp_path, generated_at="2026-12-16T16:18:00Z")
    m2 = analyze_repo(tmp_path, generated_at="2026-12-16T16:18:00Z")
    assert m1.to_json() == m2.to_json()
    assert m1.schema_version == SCHEMA_VERSION
    assert m1.repo == "samplepkg"
    assert m1.git_sha == head_sha

    out_file = tmp_path / "out" / "codepath_manifest.json"
    write_manifest(m1, out_file)
    parsed = json.loads(out_file.read_text(encoding="utf-8"))
    assert parsed["schema_version"] == "1.0.0"

    # Per-tool overrides applied
    sample_cps = [c for c in parsed["codepaths"] if c.get("parent_tool") == "samplepkg/sample_tool"]
    assert sample_cps
    assert all(c.get("min_parent_calls") == 42 for c in sample_cps)
    assert all(c.get("expected_usage") == "frequent" for c in sample_cps)

    # Staleness checks
    assert check_manifest_staleness(parsed, head_sha) is False
    assert check_manifest_staleness(parsed, "0" * 40) is True
    assert check_manifest_staleness(parsed, None) is True
    assert check_manifest_staleness({"git_sha": "unknown"}, head_sha) is True

    # Audit for cisternal assets validate
    warnings, advisories = audit_manifest_for_validate(m1, runtime_git_hash="deadbeef")
    assert any("[ProvablyWrapperDead]" in w for w in warnings)
    assert any("[taint:read_only_write]" in w for w in warnings)
    assert any("[stale_manifest]" in a for a in advisories)


@pytest.mark.skipif(not BATHOS_ROOT.is_dir(), reason="/home/marielle/projects/bathos not present")
def test_live_bathos_stepback_deficits_without_top_storm() -> None:
    """Live read-only audit on Bathos detects real step-back deficits without Top-storm."""
    manifest = analyze_repo(BATHOS_ROOT)
    data = manifest.to_dict()

    assert data["schema_version"] == "1.0.0"
    assert data["repo"] == "bathos"
    assert len(data["git_sha"]) >= 7 and data["git_sha"] != "unknown"

    # Real stepback parity/wrapper deficits detected
    deficits = data["surfaces"]["parity_deficits"]
    deficit_keys = {(d["tool"], d["kind"], d["param"]) for d in deficits}
    assert ("stepback_run", "shadowed_param", "reviewer_id") in deficit_keys
    assert ("stepback_show", "shadowed_param", "json_format") in deficit_keys
    assert ("stepback_record", "missing_workspace_root", "workspace_root") in deficit_keys

    # Real 0-prod-caller stepback orphans detected
    orphan_names = {o["qualname"] for o in data["surfaces"]["orphaned_functions"]}
    assert "get_execution_advisory" in orphan_names
    assert "check_conclude_posture" in orphan_names
    assert "evaluate_downstream_outcomes" in orphan_names

    # Real snooze_stepback_trigger read_only=True -> INSERT + swallowed_except detected
    taint_keys = {(t["kind"], t["qualname"]) for t in data["taint_findings"]}
    assert ("read_only_write", "snooze_stepback_trigger") in taint_keys
    assert ("swallowed_except", "snooze_stepback_trigger") in taint_keys

    # Guard against Top-storm false positives: DataGated must far exceed UnresolvedTop
    codepaths = data["codepaths"]
    data_gated_cnt = sum(1 for c in codepaths if c["reachability"] == "DataGated")
    unresolved_top_cnt = sum(1 for c in codepaths if c["reachability"] == "UnresolvedTop")
    assert data_gated_cnt > 0
    assert unresolved_top_cnt < data_gated_cnt
    assert any(c["guard_class"] == "invariant" for c in codepaths)


def test_analysis_package_is_strictly_stdlib_only() -> None:
    """Verify src/cisternal/analysis/*.py imports only stdlib modules and cisternal.analysis."""
    import ast

    analysis_dir = Path(__file__).resolve().parents[2] / "src" / "cisternal" / "analysis"
    forbidden_roots = {"fastmcp", "duckdb", "pyarrow", "yaml", "cyclopts", "bathos", "praxia"}
    for py_file in sorted(analysis_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root not in forbidden_roots, f"{py_file.name} imported {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0]
                assert root not in forbidden_roots, f"{py_file.name} imported from {node.module}"


def test_cli_analysis_manifest_and_validate_strict_analysis(tmp_path: Path) -> None:
    """Verify `cisternal analysis manifest` and `assets validate --strict-analysis`."""
    from cisternal.cli import app

    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "engine.py").write_text(
        """
def run_engine(flag: bool = False) -> dict:
    if not flag:
        return {"dead": True}
    return {"ok": True}
""".lstrip(),
        encoding="utf-8",
    )
    (pkg / "mcp.py").write_text(
        """
import cisternal
from demo.engine import run_engine

@cisternal.tool(registry="demo")
async def demo_tool() -> dict:
    return run_engine(flag=True)
""".lstrip(),
        encoding="utf-8",
    )
    praxia = tmp_path / ".praxia"
    praxia.mkdir()
    (praxia / "skills" / "demo").mkdir(parents=True)
    (praxia / "skills" / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo skill.\ndistinctive_strings:\n  - demo_tool\n---\n## Scope\nUse demo_tool.\n",
        encoding="utf-8",
    )
    manifest = praxia / "manifest.toml"
    manifest.write_text(
        '[plugin]\nname = "demo"\nversion = "0.1.0"\ndescription = "Demo"\nrequires_praxia = "0.0.0"\n\n'
        '[[plugin.skills]]\nname = "demo"\npath = ".praxia/skills/demo/SKILL.md"\n',
        encoding="utf-8",
    )

    out_manifest = tmp_path / "codepath_manifest.json"
    with pytest.raises(SystemExit) as exc_manifest:
        app(["analysis", "manifest", "--repo", str(tmp_path), "--out", str(out_manifest)])
    assert exc_manifest.value.code == 0
    data = json.loads(out_manifest.read_text(encoding="utf-8"))
    assert data["schema_version"] == "1.0.0"
    assert any(c["reachability"] == "ProvablyWrapperDead" for c in data["codepaths"])

    # Default validate routes analysis findings to non-fatal advisories (exit 0)
    with pytest.raises(SystemExit) as exc_default:
        app(["assets", "validate", "--manifest", str(manifest)])
    assert exc_default.value.code == 0

    # --strict-analysis turns ProvablyWrapperDead into exit 1
    with pytest.raises(SystemExit) as exc_strict:
        app(["assets", "validate", "--manifest", str(manifest), "--strict-analysis"])
    assert exc_strict.value.code == 1
