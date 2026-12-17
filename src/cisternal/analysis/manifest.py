"""Deterministic codepath_manifest.json builder, staleness checker, and validate audit (FR-4).

Provides:
- ``CodepathManifest``: schema-versioned (``1.0.0``), deterministic JSON-serializable manifest
- ``analyze_repo(repo_path) -> CodepathManifest``
- ``write_manifest(manifest, out_path) -> Path``
- ``check_manifest_staleness(manifest, runtime_git_hash) -> bool``
- ``audit_manifest_for_validate(...) -> tuple[list[str], list[str]]``
"""

from __future__ import annotations

import json
import subprocess
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cisternal.analysis.cfg_taint import CfgTaintReport, analyze_cfg_and_taint
from cisternal.analysis.lattice import (
    CodebaseIndex,
    LatticeAnalysisResult,
    index_codebase,
    propagate_parameter_lattice,
)
from cisternal.analysis.parity import SurfaceParityReport, audit_surface_parity

SCHEMA_VERSION = "1.0.0"


@dataclass(frozen=True)
class CodepathManifest:
    """Schema-versioned deterministic codepath and parity manifest."""

    schema_version: str
    repo: str
    git_sha: str
    generated_at: str
    surfaces: dict[str, Any] = field(default_factory=dict)
    codepaths: list[dict[str, Any]] = field(default_factory=list)
    taint_findings: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo": self.repo,
            "git_sha": self.git_sha,
            "generated_at": self.generated_at,
            "surfaces": self.surfaces,
            "codepaths": self.codepaths,
            "taint_findings": self.taint_findings,
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=False) + "\n"


def _resolve_repo_name(repo_path: Path) -> str:
    pyproject = repo_path / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            name = data.get("project", {}).get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return repo_path.name


def _resolve_git_sha(repo_path: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            if sha:
                return sha
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def _load_tool_overrides(repo_path: Path) -> dict[str, dict[str, Any]]:
    """Load optional per-tool ``min_parent_calls`` / ``expected_usage`` overrides."""
    overrides: dict[str, dict[str, Any]] = {}

    def _merge_tools_table(raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        for tool_key, cfg in raw.items():
            if not isinstance(tool_key, str) or not isinstance(cfg, dict):
                continue
            entry: dict[str, Any] = {}
            if (
                "min_parent_calls" in cfg
                and isinstance(cfg["min_parent_calls"], int)
                and not isinstance(cfg["min_parent_calls"], bool)
            ):
                entry["min_parent_calls"] = cfg["min_parent_calls"]
            if "expected_usage" in cfg and isinstance(cfg["expected_usage"], str):
                entry["expected_usage"] = cfg["expected_usage"]
            if entry:
                overrides[tool_key] = entry

    pyproject = repo_path / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            analysis_cfg = data.get("tool", {}).get("cisternal", {}).get("analysis", {})
            if isinstance(analysis_cfg, dict):
                _merge_tools_table(analysis_cfg.get("tools"))
        except (OSError, tomllib.TOMLDecodeError):
            pass

    analysis_toml = repo_path / ".praxia" / "analysis.toml"
    if analysis_toml.is_file():
        try:
            data = tomllib.loads(analysis_toml.read_text(encoding="utf-8"))
            _merge_tools_table(data.get("tools"))
        except (OSError, tomllib.TOMLDecodeError):
            pass

    return overrides


def _apply_override(
    item: dict[str, Any],
    overrides: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    parent_tool = item.get("parent_tool")
    if not isinstance(parent_tool, str):
        return item
    short_tool = parent_tool.split("/", 1)[-1]
    cfg = overrides.get(parent_tool) or overrides.get(short_tool)
    if not cfg:
        return item
    updated = dict(item)
    if "min_parent_calls" in cfg:
        updated["min_parent_calls"] = int(cfg["min_parent_calls"])
    if "expected_usage" in cfg:
        updated["expected_usage"] = str(cfg["expected_usage"])
    return updated


def _build_codepaths_list(
    repo_path: Path,
    repo_name: str,
    lattice: LatticeAnalysisResult,
    cfg_taint: CfgTaintReport,
    overrides: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for node in cfg_taint.codepaths:
        d = node.to_dict()
        try:
            d["file"] = str(Path(d["file"]).relative_to(repo_path))
        except ValueError:
            pass
        if d["codepath_id"] in seen_ids:
            d["codepath_id"] = f"{d['codepath_id']}_{len(seen_ids)}"
        seen_ids.add(d["codepath_id"])
        entries.append(_apply_override(d, overrides))

    # Also include wrapper-level ProvablyWrapperDead findings (e.g., shadowed/unused params)
    for wf in lattice.findings:
        cp_id = f"{wf.wrapper_fqname}:{wf.kind}:{wf.param_name or wf.line}"
        if cp_id in seen_ids:
            continue
        seen_ids.add(cp_id)
        try:
            rel_file = str(wf.file_path.relative_to(repo_path))
        except ValueError:
            rel_file = str(wf.file_path)
        mod, qual = wf.wrapper_fqname.split(":", 1) if ":" in wf.wrapper_fqname else ("", wf.wrapper_name)
        entry = {
            "codepath_id": cp_id,
            "kind": "wrapper_param" if wf.param_name else "cfg_branch",
            "module": mod,
            "qualname": qual,
            "file": rel_file,
            "line": wf.line,
            "reachability": wf.reachability,
            "guard_class": "none",
            "parent_tool": f"{repo_name}/{wf.wrapper_name}",
            "message": wf.message,
        }
        entries.append(_apply_override(entry, overrides))

    entries.sort(
        key=lambda e: (
            str(e.get("module", "")),
            str(e.get("qualname", "")),
            int(e.get("line", 0)),
            str(e.get("codepath_id", "")),
        )
    )
    return entries


def _build_surfaces_dict(
    repo_path: Path,
    parity: SurfaceParityReport,
    lattice: LatticeAnalysisResult,
    index: CodebaseIndex | None = None,
) -> dict[str, Any]:
    def _rel(p: Path) -> str:
        try:
            return str(p.relative_to(repo_path))
        except ValueError:
            return str(p)

    deficits: list[dict[str, Any]] = []
    seen_deficit_keys: set[tuple[str, str, str, str]] = set()
    for d in parity.parity_deficits:
        key = (d.tool, d.surface, d.kind, d.param)
        if key in seen_deficit_keys:
            continue
        seen_deficit_keys.add(key)
        item = d.to_dict()
        item["file"] = _rel(d.file_path)
        deficits.append(item)

    for wf in lattice.findings:
        if wf.kind == "shadowed_param" and wf.param_name:
            wrapper_fn = index.functions.get(wf.wrapper_fqname) if index is not None else None
            surface = (
                "cli"
                if wrapper_fn is not None and wrapper_fn.surface_kind == "cli"
                else "mcp"
            )
            key = (wf.wrapper_name, surface, "shadowed_param", wf.param_name)
            if key not in seen_deficit_keys:
                seen_deficit_keys.add(key)
                deficits.append(
                    {
                        "tool": wf.wrapper_name,
                        "surface": surface,
                        "kind": "shadowed_param",
                        "param": wf.param_name,
                        "detail": wf.message,
                        "file": _rel(wf.file_path),
                        "line": wf.line,
                    }
                )

    deficits.sort(key=lambda x: (x["tool"], x["surface"], x["kind"], x["param"]))

    orphans: list[dict[str, Any]] = []
    for o in parity.orphaned_functions:
        item = o.to_dict()
        item["file"] = _rel(o.file_path)
        orphans.append(item)
    orphans.sort(key=lambda x: (x["module"], x["qualname"], x["line"]))

    unbacked: list[dict[str, Any]] = []
    for u in parity.unbacked_hooks:
        item = u.to_dict()
        item["source_file"] = _rel(u.source_file)
        unbacked.append(item)
    unbacked.sort(key=lambda x: (x["source_file"], x["line"], x["kind"], x["claim"]))

    return {
        "mcp_tools": sorted(parity.mcp_tools),
        "cli_commands": sorted(parity.cli_commands),
        "parity_deficits": deficits,
        "orphaned_functions": orphans,
        "unbacked_hooks": unbacked,
    }


def analyze_repo(
    repo_path: Path,
    *,
    generated_at: str | None = None,
    tool_overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> CodepathManifest:
    """Analyze ``repo_path`` without importing target code and return ``CodepathManifest``."""
    repo_root = Path(repo_path).resolve()
    repo_name = _resolve_repo_name(repo_root)
    git_sha = _resolve_git_sha(repo_root)
    ts = generated_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    merged_overrides = _load_tool_overrides(repo_root)
    if tool_overrides:
        for k, v in tool_overrides.items():
            existing = dict(merged_overrides.get(k, {}))
            existing.update(v)
            merged_overrides[k] = existing

    index = index_codebase(repo_root)
    lattice = propagate_parameter_lattice(index)
    parity = audit_surface_parity(index)
    cfg_taint = analyze_cfg_and_taint(index, lattice, repo_name=repo_name)

    surfaces = _build_surfaces_dict(repo_root, parity, lattice, index)
    codepaths = _build_codepaths_list(repo_root, repo_name, lattice, cfg_taint, merged_overrides)

    taint_findings: list[dict[str, Any]] = []
    for tf in cfg_taint.taint_findings:
        item = tf.to_dict()
        try:
            item["file"] = str(tf.file_path.relative_to(repo_root))
        except ValueError:
            pass
        taint_findings.append(item)
    taint_findings.sort(
        key=lambda t: (str(t["module"]), str(t["qualname"]), int(t["line"]), str(t["kind"]))
    )

    return CodepathManifest(
        schema_version=SCHEMA_VERSION,
        repo=repo_name,
        git_sha=git_sha,
        generated_at=ts,
        surfaces=surfaces,
        codepaths=codepaths,
        taint_findings=taint_findings,
    )


def write_manifest(manifest: CodepathManifest, out_path: Path) -> Path:
    """Write ``manifest`` deterministically to ``out_path``."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(manifest.to_json(), encoding="utf-8")
    return out


def check_manifest_staleness(
    manifest: Mapping[str, Any] | CodepathManifest,
    runtime_git_hash: str | None,
) -> bool:
    """Return ``True`` if manifest ``git_sha`` is missing, unknown, or diverges from runtime."""
    manifest_dict = manifest.to_dict() if isinstance(manifest, CodepathManifest) else manifest
    manifest_sha = manifest_dict.get("git_sha")
    if not isinstance(manifest_sha, str):
        return True
    m_clean = manifest_sha.strip()
    if not m_clean or m_clean.lower() == "unknown":
        return True

    if runtime_git_hash is None:
        return True
    r_clean = runtime_git_hash.strip()
    if not r_clean or r_clean.lower() == "unknown":
        return True

    return m_clean != r_clean


def audit_manifest_for_validate(
    target: Path | CodepathManifest | Mapping[str, Any],
    *,
    runtime_git_hash: str | None = None,
) -> tuple[list[str], list[str]]:
    """Return ``(warnings, advisories)`` for ``cisternal assets validate``.

    ``warnings`` contains high-signal ``ProvablyWrapperDead`` and scoped contract-taint
    findings (which become fatal under ``--strict-analysis`` per Owner Ruling 2).
    ``advisories`` contains non-fatal parity deficits, orphaned helpers, unbacked
    hooks, and staleness notices.
    """
    if isinstance(target, Path):
        manifest_dict = analyze_repo(target).to_dict()
    elif isinstance(target, CodepathManifest):
        manifest_dict = target.to_dict()
    else:
        manifest_dict = dict(target)

    warnings: list[str] = []
    advisories: list[str] = []

    if runtime_git_hash is not None and check_manifest_staleness(manifest_dict, runtime_git_hash):
        advisories.append(
            f"[stale_manifest] manifest git_sha={manifest_dict.get('git_sha')!r} "
            f"diverges from runtime git_hash={runtime_git_hash!r}"
        )

    for cp in manifest_dict.get("codepaths", []):
        if isinstance(cp, dict) and cp.get("reachability") == "ProvablyWrapperDead":
            msg = cp.get("message") or (
                f"{cp.get('module')}:{cp.get('qualname')} line {cp.get('line')} "
                f"({cp.get('codepath_id')})"
            )
            warnings.append(f"[ProvablyWrapperDead] {msg}")

    for tf in manifest_dict.get("taint_findings", []):
        if isinstance(tf, dict):
            warnings.append(
                f"[taint:{tf.get('kind')}] {tf.get('file')}:{tf.get('line')} {tf.get('message')}"
            )

    surfaces = manifest_dict.get("surfaces", {})
    if isinstance(surfaces, dict):
        for deficit in surfaces.get("parity_deficits", []):
            if isinstance(deficit, dict):
                advisories.append(
                    f"[parity:{deficit.get('kind')}] {deficit.get('tool')} "
                    f"({deficit.get('surface')}): {deficit.get('detail')}"
                )
        for orphan in surfaces.get("orphaned_functions", []):
            if isinstance(orphan, dict):
                advisories.append(
                    f"[orphan] {orphan.get('fqname')} ({orphan.get('file')}:{orphan.get('line')}) "
                    f"has 0 production callers (test_callers={orphan.get('test_callers', 0)})"
                )
        for claim in surfaces.get("unbacked_hooks", []):
            if isinstance(claim, dict):
                advisories.append(
                    f"[{claim.get('kind')}] {claim.get('source_file')}:{claim.get('line')} "
                    f"{claim.get('detail')}"
                )

    return warnings, advisories


__all__ = [
    "SCHEMA_VERSION",
    "CodepathManifest",
    "analyze_repo",
    "audit_manifest_for_validate",
    "check_manifest_staleness",
    "write_manifest",
]
