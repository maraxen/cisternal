"""Tests for FR-2: cross-surface bipartite parity, orphan helpers, and unbacked hooks."""

from __future__ import annotations

from pathlib import Path

from cisternal.analysis.lattice import index_codebase
from cisternal.analysis.parity import audit_surface_parity


def test_orphan_helper_detection_respects_entrypoints_exports_and_tests(tmp_path: Path) -> None:
    """Detect 0-prod-caller helpers while respecting entrypoints, public exports, and tests."""
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(
        '__all__ = ["public_api"]\nfrom demo.api import public_api\n',
        encoding="utf-8",
    )
    (pkg / "api.py").write_text(
        """
def public_api() -> str:
    return "public"
""".lstrip(),
        encoding="utf-8",
    )
    (pkg / "engine.py").write_text(
        """
def used_helper(x: int) -> int:
    return x + 1

def orphan_helper(x: int) -> int:
    return x * 2

def tested_only_orphan_helper() -> str:
    return "never called in prod"
""".lstrip(),
        encoding="utf-8",
    )
    (pkg / "mcp.py").write_text(
        """
import cisternal
from demo.engine import used_helper

@cisternal.tool(registry="demo")
async def do_work(x: int) -> int:
    return used_helper(x)
""".lstrip(),
        encoding="utf-8",
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_demo.py").write_text(
        """
from demo.engine import tested_only_orphan_helper

def test_something() -> None:
    assert tested_only_orphan_helper() == "never called in prod"
""".lstrip(),
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    report = audit_surface_parity(idx)

    orphan_names = {o.qualname for o in report.orphaned_functions}
    assert "orphan_helper" in orphan_names
    assert "tested_only_orphan_helper" in orphan_names
    assert "used_helper" not in orphan_names
    assert "public_api" not in orphan_names
    assert "do_work" not in orphan_names
    assert "test_something" not in orphan_names

    by_name = {o.qualname: o for o in report.orphaned_functions}
    assert by_name["orphan_helper"].prod_callers == 0
    assert by_name["orphan_helper"].test_callers == 0
    assert by_name["tested_only_orphan_helper"].prod_callers == 0
    assert by_name["tested_only_orphan_helper"].test_callers == 1


def test_missing_workspace_root_and_cli_param_parity(tmp_path: Path) -> None:
    """Detect MCP-vs-CLI parameter drift and missing workspace_root/catalog_dir across siblings."""
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "engine.py").write_text(
        """
def status_fn(campaign_id: str, workspace_root: str = "", catalog_dir: str = "") -> dict:
    return {"id": campaign_id}

def resolve_fn(campaign_id: str, catalog_dir: str = "", workspace_root: str = "") -> dict:
    return {"id": campaign_id}
""".lstrip(),
        encoding="utf-8",
    )
    (pkg / "mcp.py").write_text(
        """
import cisternal
from demo.engine import resolve_fn, status_fn

@cisternal.tool(registry="demo")
async def stepback_status(
    campaign_id: str,
    workspace_root: str = "",
    catalog_dir: str = "",
) -> dict:
    return status_fn(campaign_id, workspace_root=workspace_root, catalog_dir=catalog_dir)

@cisternal.tool(registry="demo")
async def stepback_resolve(campaign_id: str, reviewer_id: str | None = None) -> dict:
    return resolve_fn(campaign_id)
""".lstrip(),
        encoding="utf-8",
    )
    (pkg / "cli.py").write_text(
        """
import cyclopts
from demo.engine import resolve_fn

stepback_app = cyclopts.App(name="stepback")

@stepback_app.command(name="resolve")
def stepback_resolve_cmd(campaign_id: str, catalog_dir: str = "", json_output: bool = False) -> None:
    resolve_fn(campaign_id, catalog_dir=catalog_dir)
""".lstrip(),
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    report = audit_surface_parity(idx)

    assert report.mcp_tools == ["stepback_resolve", "stepback_status"]
    assert "stepback resolve" in report.cli_commands
    assert report.paired_surfaces.get("stepback_resolve") == "stepback resolve"

    kinds_params = {(d.tool, d.kind, d.param) for d in report.parity_deficits}
    assert ("stepback_resolve", "missing_workspace_root", "workspace_root") in kinds_params
    assert ("stepback_resolve", "missing_catalog_dir", "catalog_dir") in kinds_params
    assert ("stepback_resolve", "dropped_param", "reviewer_id") in kinds_params
    # Pure CLI flag `json_output` should not be flagged as a missing MCP param
    assert ("stepback_resolve", "missing_cli_param", "json_output") not in kinds_params


def test_unbacked_hook_and_trigger_claims(tmp_path: Path) -> None:
    """Detect unbacked [[plugin.hook_specs]] scripts and SKILL.md hook/trigger claims."""
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "runner.py").write_text(
        """
def execute_run(name: str) -> str:
    return name
""".lstrip(),
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        """
[project]
name = "demo"
version = "0.1.0"

[project.scripts]
demo-real-hook = "demo.runner:execute_run"
""".lstrip(),
        encoding="utf-8",
    )
    praxia_dir = tmp_path / ".praxia"
    praxia_dir.mkdir()
    (praxia_dir / "manifest.toml").write_text(
        """
[plugin]
name = "demo"

[[plugin.skills]]
name = "demo-skill"
path = "skills/demo-skill/SKILL.md"

[[plugin.hook_specs]]
event = "PreToolUse"
matcher = ".*"
script = "demo-missing-hook"
""".lstrip(),
        encoding="utf-8",
    )
    skill_dir = tmp_path / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        """---
name: demo-skill
description: Demo skill
---
Step-back triggers run automatically after runs complete in runner.py and via `ghost-nudge-hook`.
""",
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    report = audit_surface_parity(idx)

    claim_kinds = {(u.kind, u.claim) for u in report.unbacked_hooks}
    assert ("unbacked_hook_spec", "demo-missing-hook") in claim_kinds
    assert ("unbacked_hook_reference", "ghost-nudge-hook") in claim_kinds
    assert ("unbacked_trigger_hook", "runner.py") in claim_kinds
