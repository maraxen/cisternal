"""Cross-surface bipartite graph auditor for MCP, CLI, helpers, and docs/skills (FR-2).

Links:
- ``@cisternal.tool`` / FastMCP (``@server.tool`` / ``@mcp.tool``) MCP tools
- Cyclopts CLI handlers (``@*.command``)
- Production runners / hooks / internal helpers
- ``.praxia/manifest.toml`` and ``SKILL.md`` references

Detects:
- 0-caller orphaned production helpers (respecting entrypoints, top-level public
  exports, and tests)
- MCP-vs-CLI parameter parity deficits (dropped/shadowed parameters and missing
  ``workspace_root`` / ``catalog_dir`` parity across sibling tools)
- Unbacked hook or trigger claims in ``.praxia/manifest.toml`` and ``SKILL.md``
"""

from __future__ import annotations

import ast
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from cisternal.analysis.lattice import CodebaseIndex, FunctionInfo

_CLI_ONLY_FLAGS = frozenset({"json_output", "quiet", "yes", "interactive_tty", "verbose"})
_CONTEXT_PATH_PARAMS = ("workspace_root", "catalog_dir")
_PYTHON_BUILTINS_AND_DOCS = frozenset(
    {
        "all",
        "any",
        "bool",
        "dict",
        "float",
        "int",
        "len",
        "list",
        "max",
        "min",
        "open",
        "print",
        "set",
        "sorted",
        "str",
        "sum",
        "tuple",
    }
)

_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_HOOK_SCRIPT_RE = re.compile(r"\b([a-z][a-z0-9]*(?:-[a-z0-9]+)*-hook)\b")
_MODULE_REF_RE = re.compile(r"\b([a-z_][a-z0-9_]*\.py)\b")
_CALL_NAME_RE = re.compile(r"\b([a-z_][a-z0-9_]*)\s*\(")
_SERVER_TOOL_RE = re.compile(r"^([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)$")
_RAW_MCP_RE = re.compile(r"^mcp__(?:plugin_[a-zA-Z0-9_-]+_)?([a-zA-Z0-9_-]+)__([a-zA-Z0-9_-]+)$")


@dataclass(frozen=True)
class OrphanedFunction:
    """Production function with zero production callers."""

    module: str
    qualname: str
    fqname: str
    file_path: Path
    line: int
    prod_callers: int
    test_callers: int
    exported_in_subpackage: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "module": self.module,
            "qualname": self.qualname,
            "fqname": self.fqname,
            "file": str(self.file_path),
            "line": self.line,
            "prod_callers": self.prod_callers,
            "test_callers": self.test_callers,
            "exported_in_subpackage": self.exported_in_subpackage,
        }


@dataclass(frozen=True)
class ParityDeficit:
    """Cross-surface parameter or wiring parity gap."""

    tool: str
    surface: Literal["mcp", "cli", "both"]
    kind: str
    param: str
    detail: str
    file_path: Path
    line: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "surface": self.surface,
            "kind": self.kind,
            "param": self.param,
            "detail": self.detail,
            "file": str(self.file_path),
            "line": self.line,
        }


@dataclass(frozen=True)
class UnbackedHookClaim:
    """Hook or trigger claim in manifest/skills without code backing."""

    source_file: Path
    line: int
    kind: str
    claim: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_file": str(self.source_file),
            "line": self.line,
            "kind": self.kind,
            "claim": self.claim,
            "detail": self.detail,
        }


@dataclass
class SurfaceParityReport:
    """Complete FR-2 cross-surface audit report."""

    mcp_tools: list[str] = field(default_factory=list)
    cli_commands: list[str] = field(default_factory=list)
    paired_surfaces: dict[str, str] = field(default_factory=dict)
    orphaned_functions: list[OrphanedFunction] = field(default_factory=list)
    parity_deficits: list[ParityDeficit] = field(default_factory=list)
    unbacked_hooks: list[UnbackedHookClaim] = field(default_factory=list)


def _read_pyproject_info(repo_path: Path) -> tuple[str | None, dict[str, str], set[str]]:
    """Read project name, [project.scripts], and [project.entry-points] targets."""
    pyproject = repo_path / "pyproject.toml"
    if not pyproject.is_file():
        return None, {}, set()
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None, {}, set()

    proj = data.get("project", {})
    proj_name = proj.get("name") if isinstance(proj, dict) else None
    scripts: dict[str, str] = {}
    ep_targets: set[str] = set()

    raw_scripts = proj.get("scripts", {}) if isinstance(proj, dict) else {}
    if isinstance(raw_scripts, dict):
        for k, v in raw_scripts.items():
            if isinstance(k, str) and isinstance(v, str):
                scripts[k] = v
                ep_targets.add(v.split(":", 1)[0] + ":" + v.split(":", 1)[1] if ":" in v else v)

    raw_eps = proj.get("entry-points", {}) if isinstance(proj, dict) else {}
    if isinstance(raw_eps, dict):
        for group in raw_eps.values():
            if isinstance(group, dict):
                for v in group.values():
                    if isinstance(v, str) and ":" in v:
                        mod_p, attr_p = v.split(":", 1)
                        ep_targets.add(f"{mod_p}:{attr_p}")

    return (proj_name if isinstance(proj_name, str) else None), scripts, ep_targets


def _read_manifest_toml(repo_path: Path) -> dict[str, Any]:
    manifest_path = repo_path / ".praxia" / "manifest.toml"
    if not manifest_path.is_file():
        return {}
    try:
        return tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _normalize_surface_key(name: str) -> str:
    s = name.strip().lower().replace("-", "_").replace(" ", "_")
    if s.endswith("_cmd"):
        s = s[:-4]
    return s


def _collect_all_references(
    index: CodebaseIndex,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Build (prod_callers, test_callers) maps keyed by target fqname."""
    prod_refs: dict[str, set[str]] = {fq: set() for fq in index.functions}
    test_refs: dict[str, set[str]] = {fq: set() for fq in index.functions}

    # Index short name -> possible fqnames for fallback symbol resolution
    by_short_name: dict[str, list[str]] = {}
    for fq, fn in index.functions.items():
        by_short_name.setdefault(fn.qualname.split(".")[-1], []).append(fq)

    for caller in index.functions.values():
        target_map = test_refs if caller.is_test else prod_refs
        mod_info = index.modules[caller.module]

        # Direct resolved calls
        for call in caller.call_sites:
            if call.callee_fqname and call.callee_fqname != caller.fqname:
                target_map.setdefault(call.callee_fqname, set()).add(caller.fqname)
            elif call.callee_fqname is None:
                short = call.callee_name.split(".")[-1]
                # If imported by name in caller's module or local scope
                if short in caller.local_imports or short in mod_info.imports:
                    sym = caller.local_imports.get(short) or mod_info.imports.get(short, "")
                    if "." in sym:
                        m, f = sym.rsplit(".", 1)
                        cand = f"{m}:{f}"
                        if cand in index.functions and cand != caller.fqname:
                            target_map.setdefault(cand, set()).add(caller.fqname)
                elif "." in call.callee_name:
                    # Method call on instance, e.g., obj.helper()
                    cands = by_short_name.get(short, [])
                    if len(cands) == 1 and cands[0] != caller.fqname:
                        target_map.setdefault(cands[0], set()).add(caller.fqname)

        # Callback / dispatch-table references (non-call Name loads inside function body)
        for name in caller.used_names:
            if name in caller.local_imports or name in mod_info.imports:
                sym = caller.local_imports.get(name) or mod_info.imports.get(name, "")
                if "." in sym:
                    m, f = sym.rsplit(".", 1)
                    cand = f"{m}:{f}"
                    if cand in index.functions and cand != caller.fqname:
                        target_map.setdefault(cand, set()).add(caller.fqname)
            else:
                same_mod = f"{caller.module}:{name}"
                if same_mod in index.functions and same_mod != caller.fqname:
                    target_map.setdefault(same_mod, set()).add(caller.fqname)

    # Module-level references (e.g., dispatch tables HANDLERS = {"x": fn}, decorators, etc.)
    for mod in index.modules.values():
        if mod.is_test:
            continue
        target_map = prod_refs
        for stmt in mod.tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Import, ast.ImportFrom)):
                continue
            for node in ast.walk(stmt):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    sym = mod.imports.get(node.id, "")
                    if "." in sym:
                        m, f = sym.rsplit(".", 1)
                        cand = f"{m}:{f}"
                        if cand in index.functions:
                            target_map.setdefault(cand, set()).add(f"{mod.module}:<module>")
                    same_mod = f"{mod.module}:{node.id}"
                    if same_mod in index.functions:
                        target_map.setdefault(same_mod, set()).add(f"{mod.module}:<module>")

    # Also count test-file references from fast test symbol scan
    for fq, fn in index.functions.items():
        if fn.is_test:
            continue
        short = fn.qualname.split(".")[-1]
        if fq in index.test_referenced_names:
            test_refs.setdefault(fq, set()).update(index.test_referenced_names[fq])
        elif f"*:{short}" in index.test_referenced_names and len(by_short_name.get(short, [])) == 1:
            test_refs.setdefault(fq, set()).update(index.test_referenced_names[f"*:{short}"])

    return prod_refs, test_refs


def _is_exempt_from_orphan(
    fn: FunctionInfo,
    index: CodebaseIndex,
    script_targets: set[str],
) -> bool:
    if fn.is_test:
        return True
    if fn.surface_kind != "internal":
        return True
    if fn.fqname in script_targets:
        return True
    short = fn.qualname.split(".")[-1]
    if short.startswith("__") and short.endswith("__"):
        return True
    if short == "main" or short.startswith("visit_"):
        return True
    # Methods on classes (especially AST visitors, dataclasses, Pydantic validators, protocols)
    # are often invoked dynamically via dispatch/inheritance unless standalone module helpers.
    if fn.parent_class is not None:
        return True
    # Top-level package public exports (e.g. `pkg/__init__.py` `__all__` / `_LAZY`)
    if fn.fqname in index.top_level_exports:
        return True
    mod_info = index.modules.get(fn.module)
    if mod_info and mod_info.is_package_init and "." not in fn.module:
        return True
    # Module-level __all__ in non-internal public modules? Wait: subpackage __init__.py
    # re-exports (like stepback/__init__.py) are NOT top-level exports, so we flag
    # 0-prod-caller functions even if re-exported by a subpackage __init__.py.
    for dec in fn.decorators:
        if dec.raw_name in ("property", "abstractmethod", "override", "staticmethod", "classmethod"):
            return True
    return False


def _audit_orphans(
    index: CodebaseIndex,
    prod_refs: dict[str, set[str]],
    test_refs: dict[str, set[str]],
    script_targets: set[str],
) -> list[OrphanedFunction]:
    subpkg_exports: set[str] = set()
    for mod in index.modules.values():
        if not mod.is_test and mod.is_package_init and "." in mod.module:
            subpkg_exports.update(mod.exports)

    orphans: list[OrphanedFunction] = []
    for fq, fn in sorted(index.functions.items()):
        if _is_exempt_from_orphan(fn, index, script_targets):
            continue
        p_callers = len(prod_refs.get(fq, set()))
        t_callers = len(test_refs.get(fq, set()))
        if p_callers == 0:
            short = fn.qualname.split(".")[-1]
            orphans.append(
                OrphanedFunction(
                    module=fn.module,
                    qualname=fn.qualname,
                    fqname=fq,
                    file_path=fn.file_path,
                    line=fn.line,
                    prod_callers=0,
                    test_callers=t_callers,
                    exported_in_subpackage=short in subpkg_exports,
                )
            )
    return orphans


def _param_names(fn: FunctionInfo) -> set[str]:
    return {
        p.name
        for p in fn.params
        if p.name not in ("self", "cls") and p.kind not in ("vararg", "kwarg")
    }


def _direct_engine_callees(fn: FunctionInfo, index: CodebaseIndex) -> list[FunctionInfo]:
    out: list[FunctionInfo] = []
    for call in fn.call_sites:
        if call.callee_fqname and call.callee_fqname in index.functions:
            callee = index.functions[call.callee_fqname]
            if not callee.is_test and callee.surface_kind == "internal":
                out.append(callee)
    return out


def _tool_family_prefix(name: str) -> str | None:
    if "_" in name:
        return name.split("_", 1)[0]
    return None


def _audit_surface_parity(
    index: CodebaseIndex,
) -> tuple[list[str], list[str], dict[str, str], list[ParityDeficit]]:
    mcp_fns: dict[str, FunctionInfo] = {}
    cli_fns: dict[str, FunctionInfo] = {}

    for fn in index.functions.values():
        if fn.is_test:
            continue
        if fn.surface_kind in ("mcp", "both") and fn.surface_name:
            mcp_fns[fn.surface_name] = fn
        if fn.surface_kind in ("cli", "both") and fn.cli_command_name:
            cli_fns[fn.cli_command_name] = fn

    mcp_by_norm = {_normalize_surface_key(k): (k, v) for k, v in mcp_fns.items()}
    cli_by_norm = {_normalize_surface_key(k): (k, v) for k, v in cli_fns.items()}

    paired: dict[str, str] = {}
    deficits: list[ParityDeficit] = []

    # 1. Pair MCP tools with CLI commands (exact normalized name or shared engine callee)
    cli_by_callee: dict[str, list[tuple[str, FunctionInfo]]] = {}
    for cli_name, cli_fn in cli_fns.items():
        for callee in _direct_engine_callees(cli_fn, index):
            cli_by_callee.setdefault(callee.fqname, []).append((cli_name, cli_fn))

    for norm_key, (mcp_name, mcp_fn) in sorted(mcp_by_norm.items()):
        cli_pair: tuple[str, FunctionInfo] | None = cli_by_norm.get(norm_key)
        if cli_pair is None:
            for callee in _direct_engine_callees(mcp_fn, index):
                cands = cli_by_callee.get(callee.fqname, [])
                if len(cands) == 1:
                    cli_pair = cands[0]
                    break

        if cli_pair is not None:
            cli_name, cli_fn = cli_pair
            paired[mcp_name] = cli_name

            mcp_params = _param_names(mcp_fn)
            cli_params = _param_names(cli_fn)

            # Check params present on CLI (non-CLI-only) missing on MCP
            for p in sorted(cli_params - mcp_params):
                if p in _CLI_ONLY_FLAGS:
                    continue
                deficits.append(
                    ParityDeficit(
                        tool=mcp_name,
                        surface="mcp",
                        kind="missing_cli_param",
                        param=p,
                        detail=f"CLI command {cli_name!r} exposes {p!r} which MCP tool {mcp_name!r} omits",
                        file_path=mcp_fn.file_path,
                        line=mcp_fn.line,
                    )
                )

            # Check params present on MCP missing on CLI
            for p in sorted(mcp_params - cli_params):
                if p in ("format", "json_format") and "json_output" in cli_params:
                    continue
                if p in ("force_agent", "strict_agent_refusal"):
                    continue
                deficits.append(
                    ParityDeficit(
                        tool=cli_name,
                        surface="cli",
                        kind="missing_mcp_param",
                        param=p,
                        detail=f"MCP tool {mcp_name!r} exposes {p!r} which CLI command {cli_name!r} omits",
                        file_path=cli_fn.file_path,
                        line=cli_fn.line,
                    )
                )

        # Check dropped / unused parameters on MCP wrapper itself
        for p in mcp_fn.params:
            if p.name in ("self", "cls") or p.name.startswith("_") or p.kind in ("vararg", "kwarg"):
                continue
            if p.name not in mcp_fn.used_names:
                deficits.append(
                    ParityDeficit(
                        tool=mcp_name,
                        surface="mcp",
                        kind="dropped_param",
                        param=p.name,
                        detail=f"MCP tool {mcp_name!r} accepts {p.name!r} but never forwards or reads it",
                        file_path=mcp_fn.file_path,
                        line=mcp_fn.line,
                    )
                )

        # Check engine callee context params (`workspace_root`, `catalog_dir`) omitted by MCP tool
        mcp_params = _param_names(mcp_fn)
        for callee in _direct_engine_callees(mcp_fn, index):
            callee_params = _param_names(callee)
            for ctx_param in _CONTEXT_PATH_PARAMS:
                if ctx_param in callee_params and ctx_param not in mcp_params:
                    deficits.append(
                        ParityDeficit(
                            tool=mcp_name,
                            surface="mcp",
                            kind=f"missing_{ctx_param}",
                            param=ctx_param,
                            detail=(
                                f"MCP tool {mcp_name!r} omits {ctx_param!r} even though callee "
                                f"{callee.qualname!r} accepts it"
                            ),
                            file_path=mcp_fn.file_path,
                            line=mcp_fn.line,
                        )
                    )

    # 2. Sibling-tool `workspace_root` / `catalog_dir` parity across MCP tool families
    families: dict[str, list[tuple[str, FunctionInfo]]] = {}
    for mcp_name, mcp_fn in sorted(mcp_fns.items()):
        prefix = _tool_family_prefix(mcp_name)
        if prefix:
            families.setdefault(prefix, []).append((mcp_name, mcp_fn))

    existing_deficit_keys = {(d.tool, d.surface, d.param) for d in deficits}
    for prefix, members in sorted(families.items()):
        if len(members) < 2:
            continue
        for ctx_param in _CONTEXT_PATH_PARAMS:
            has_ctx = [name for name, fn in members if ctx_param in _param_names(fn)]
            if not has_ctx:
                continue
            for mcp_name, mcp_fn in members:
                if ctx_param not in _param_names(mcp_fn):
                    key = (mcp_name, "mcp", ctx_param)
                    if key not in existing_deficit_keys:
                        existing_deficit_keys.add(key)
                        deficits.append(
                            ParityDeficit(
                                tool=mcp_name,
                                surface="mcp",
                                kind=f"missing_{ctx_param}",
                                param=ctx_param,
                                detail=(
                                    f"Sibling tools in {prefix}_* family expose {ctx_param!r} "
                                    f"({', '.join(has_ctx[:3])}), but {mcp_name!r} omits it"
                                ),
                                file_path=mcp_fn.file_path,
                                line=mcp_fn.line,
                            )
                        )

    return sorted(mcp_fns.keys()), sorted(cli_fns.keys()), paired, deficits


def _audit_manifest_and_skills(
    repo_path: Path,
    index: CodebaseIndex,
    manifest: dict[str, Any],
    scripts: dict[str, str],
    mcp_tools: list[str],
    cli_commands: list[str],
) -> list[UnbackedHookClaim]:
    claims: list[UnbackedHookClaim] = []
    manifest_path = repo_path / ".praxia" / "manifest.toml"
    plugin = manifest.get("plugin", {}) if isinstance(manifest, dict) else {}
    if not isinstance(plugin, dict):
        plugin = {}

    plugin_name = plugin.get("name") if isinstance(plugin.get("name"), str) else repo_path.name
    cli_bins = set(scripts.keys())
    cli_cmd_set = set(cli_commands)
    mcp_tool_set = set(mcp_tools)
    known_hook_scripts: set[str] = set()

    # Index repo non-ignored filenames once so hook checks don't walk .venv
    repo_file_names: set[str] = set()
    discovered_skill_paths: list[Path] = []
    skip_dirs = {"build", "dist", "fixtures", "golden", "node_modules", "logs", "data", "__pycache__"}
    for root, dirnames, filenames in os.walk(repo_path):
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and d not in skip_dirs
        )
        root_p = Path(root)
        for fname in filenames:
            repo_file_names.add(fname)
            if fname == "SKILL.md":
                discovered_skill_paths.append(root_p / fname)
    discovered_skill_paths.sort()

    # Check [[plugin.hook_specs]]
    hook_specs = plugin.get("hook_specs", [])
    if isinstance(hook_specs, list):
        for spec in hook_specs:
            if not isinstance(spec, dict):
                continue
            script = spec.get("script")
            if not isinstance(script, str) or not script.strip():
                continue
            script_bin = script.split()[0]
            known_hook_scripts.add(script_bin)
            backed = False
            if script_bin in scripts:
                target = scripts[script_bin]
                if ":" in target:
                    mod_p, attr_p = target.split(":", 1)
                    backed = f"{mod_p}:{attr_p}" in index.functions or mod_p in index.modules
                else:
                    backed = target in index.modules
            elif (repo_path / script_bin).is_file() or script_bin in repo_file_names:
                backed = True

            if not backed:
                claims.append(
                    UnbackedHookClaim(
                        source_file=manifest_path,
                        line=1,
                        kind="unbacked_hook_spec",
                        claim=script,
                        detail=(
                            f"manifest [[plugin.hook_specs]] references script {script!r} "
                            f"which is missing from [project.scripts] and repo files"
                        ),
                    )
                )

    # Collect SKILL.md files from manifest [[plugin.skills]] or repo glob
    skill_paths: list[Path] = []
    manifest_skills = plugin.get("skills", [])
    if isinstance(manifest_skills, list):
        for entry in manifest_skills:
            if not isinstance(entry, dict):
                continue
            raw_p = entry.get("path")
            if isinstance(raw_p, str):
                p = repo_path / raw_p
                if p.is_file():
                    skill_paths.append(p)
                else:
                    claims.append(
                        UnbackedHookClaim(
                            source_file=manifest_path,
                            line=1,
                            kind="missing_skill_file",
                            claim=raw_p,
                            detail=f"manifest [[plugin.skills]] points to missing file {raw_p!r}",
                        )
                    )
            if "triggers" in entry and entry["triggers"]:
                claims.append(
                    UnbackedHookClaim(
                        source_file=manifest_path,
                        line=1,
                        kind="unbacked_manifest_triggers",
                        claim=str(entry.get("name", "")),
                        detail=(
                            "manifest [[plugin.skills]] declares 'triggers' which is ignored "
                            "by ManifestAssetSource unless mirrored in SKILL.md frontmatter"
                        ),
                    )
                )

    for disc in discovered_skill_paths:
        if disc not in skill_paths:
            skill_paths.append(disc)

    # Check SKILL.md references against discovered hooks, triggers, MCP tools, and CLI commands
    for skill_path in skill_paths:
        try:
            lines = skill_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue

        in_fence = False
        for lineno, line in enumerate(lines, start=1):
            stripped = line.strip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue

            # Check backticked hook names, tool calls, and CLI commands
            for token in _BACKTICK_RE.findall(line):
                tok = token.strip()
                # 1) Hook script references like `my-missing-hook`
                hm = _HOOK_SCRIPT_RE.fullmatch(tok)
                if hm:
                    hook_name = hm.group(1)
                    if (
                        hook_name not in scripts
                        and hook_name not in known_hook_scripts
                        and hook_name not in repo_file_names
                    ):
                        claims.append(
                            UnbackedHookClaim(
                                source_file=skill_path,
                                line=lineno,
                                kind="unbacked_hook_reference",
                                claim=hook_name,
                                detail=f"SKILL.md references hook {hook_name!r} with no backing script",
                            )
                        )
                    continue

                # 2) Server/tool or mcp__server__tool references
                raw_mcp = _RAW_MCP_RE.match(tok.removesuffix("()"))
                if raw_mcp and mcp_tool_set:
                    srv, tname = raw_mcp.groups()
                    if srv == plugin_name and tname not in mcp_tool_set:
                        claims.append(
                            UnbackedHookClaim(
                                source_file=skill_path,
                                line=lineno,
                                kind="unbacked_mcp_tool",
                                claim=tok,
                                detail=f"SKILL.md references MCP tool {tname!r} not found in server",
                            )
                        )
                    continue

                st = _SERVER_TOOL_RE.match(tok.removesuffix("()"))
                if st and mcp_tool_set:
                    srv, tname = st.groups()
                    if srv == plugin_name and tname not in mcp_tool_set:
                        claims.append(
                            UnbackedHookClaim(
                                source_file=skill_path,
                                line=lineno,
                                kind="unbacked_mcp_tool",
                                claim=tok,
                                detail=f"SKILL.md references tool {tok!r} not found in MCP surface",
                            )
                        )
                    continue

                # 3) Explicit CLI invocations like `bth stepback foo`
                parts = tok.split()
                if len(parts) >= 2 and parts[0] in cli_bins and cli_cmd_set:
                    # Try 2-word `group cmd` or 1-word `cmd`
                    two_word = f"{parts[1]} {parts[2]}" if len(parts) >= 3 and not parts[2].startswith("-") else ""
                    one_word = parts[1] if not parts[1].startswith("-") else ""
                    if two_word and two_word not in cli_cmd_set and one_word not in cli_cmd_set:
                        # Check if parts[1] is a known group at all
                        known_groups = {c.split(" ", 1)[0] for c in cli_cmd_set if " " in c}
                        if parts[1] in known_groups:
                            claims.append(
                                UnbackedHookClaim(
                                    source_file=skill_path,
                                    line=lineno,
                                    kind="unbacked_cli_command",
                                    claim=tok,
                                    detail=f"SKILL.md references CLI command {two_word!r} not found in CLI handlers",
                                )
                            )

                # 4) Backticked function call like `foo_trigger(...)` (skip regexes & builtins)
                cm = _CALL_NAME_RE.match(tok)
                if cm and mcp_tool_set and not any(ch in tok for ch in "|?*+["):
                    fn_cand = cm.group(1)
                    if (
                        fn_cand not in _PYTHON_BUILTINS_AND_DOCS
                        and fn_cand not in mcp_tool_set
                        and not any(f.qualname.split(".")[-1] == fn_cand for f in index.functions.values())
                    ):
                        claims.append(
                            UnbackedHookClaim(
                                source_file=skill_path,
                                line=lineno,
                                kind="unbacked_tool_call",
                                claim=tok,
                                detail=f"SKILL.md references callable {fn_cand!r} not found in codebase",
                            )
                        )

            # Check prose claims linking triggers/hooks to specific `.py` modules (e.g., `runner.py`)
            lower_line = line.lower()
            if "trigger" in lower_line or "hook" in lower_line:
                for mod_file in _MODULE_REF_RE.findall(line):
                    matching_mods = [
                        m
                        for m in index.modules.values()
                        if not m.is_test and m.file_path.name == mod_file
                    ]
                    if matching_mods:
                        calls_trigger_or_hook = any(
                            "trigger" in call.callee_name.lower()
                            or "hook" in call.callee_name.lower()
                            for m in matching_mods
                            for fn in m.functions.values()
                            for call in fn.call_sites
                        )
                        if not calls_trigger_or_hook:
                            claims.append(
                                UnbackedHookClaim(
                                    source_file=skill_path,
                                    line=lineno,
                                    kind="unbacked_trigger_hook",
                                    claim=mod_file,
                                    detail=(
                                        f"SKILL.md claims triggers/hooks run in {mod_file!r}, "
                                        f"but {mod_file!r} has no trigger/hook calls"
                                    ),
                                )
                            )

    return claims


def audit_surface_parity(
    index: CodebaseIndex,
) -> SurfaceParityReport:
    """Run full cross-surface bipartite parity, orphan, and hook/skill audit."""
    _, scripts, ep_targets = _read_pyproject_info(index.repo_path)
    manifest = _read_manifest_toml(index.repo_path)

    # Include hook_specs script targets in script_targets
    hook_specs = manifest.get("plugin", {}).get("hook_specs", []) if isinstance(manifest.get("plugin"), dict) else []
    script_targets = set(ep_targets)
    if isinstance(hook_specs, list):
        for hs in hook_specs:
            if isinstance(hs, dict) and isinstance(hs.get("script"), str):
                sc = hs["script"]
                if sc in scripts and ":" in scripts[sc]:
                    script_targets.add(scripts[sc])

    prod_refs, test_refs = _collect_all_references(index)
    orphans = _audit_orphans(index, prod_refs, test_refs, script_targets)
    mcp_tools, cli_commands, paired, deficits = _audit_surface_parity(index)
    unbacked = _audit_manifest_and_skills(
        index.repo_path,
        index,
        manifest,
        scripts,
        mcp_tools,
        cli_commands,
    )

    return SurfaceParityReport(
        mcp_tools=mcp_tools,
        cli_commands=cli_commands,
        paired_surfaces=paired,
        orphaned_functions=orphans,
        parity_deficits=deficits,
        unbacked_hooks=unbacked,
    )


__all__ = [
    "OrphanedFunction",
    "ParityDeficit",
    "SurfaceParityReport",
    "UnbackedHookClaim",
    "audit_surface_parity",
]
