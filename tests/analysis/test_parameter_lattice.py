"""Tests for FR-1: 4-point parameter lattice, lazy import indexing, and wrapper propagation."""

from __future__ import annotations

from pathlib import Path

from cisternal.analysis.lattice import (
    BOTTOM,
    EMPTY_OR_NONE,
    TOP,
    Const,
    FiniteSet,
    Top,
    index_codebase,
    join,
    meet,
    propagate_parameter_lattice,
)


def test_lattice_join_and_meet_algebra() -> None:
    """Verify 4-point lattice join/meet laws including True vs 1 distinction."""
    c_true = Const(True)
    c_one = Const(1)
    c_a = Const("a")
    c_b = Const("b")

    assert join(BOTTOM, c_a) == c_a
    assert join(c_a, BOTTOM) == c_a
    assert join(c_a, c_a) == c_a
    assert join(c_a, c_b) == FiniteSet(frozenset({"a", "b"}))
    assert join(c_true, c_one) == FiniteSet(frozenset({True, 1}))
    assert join(c_a, TOP) == TOP
    assert join(EMPTY_OR_NONE, EMPTY_OR_NONE) == EMPTY_OR_NONE

    assert meet(TOP, c_a) == c_a
    assert meet(c_a, c_b) == BOTTOM
    assert meet(FiniteSet(frozenset({"a", "b"})), c_a) == c_a
    assert meet(FiniteSet(frozenset({"a", "b"})), FiniteSet(frozenset({"b", "c"}))) == c_b
    assert meet(EMPTY_OR_NONE, Const("a")) == BOTTOM
    assert meet(EMPTY_OR_NONE, Const("")) == EMPTY_OR_NONE


def test_lazy_import_and_wrapper_forwarding(tmp_path: Path) -> None:
    """Resolve function-local lazy imports and multi-hop wrapper forwarding."""
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "engine.py").write_text(
        """
def run_engine(campaign_id: str, force_agent: bool = False, mode: str = "auto") -> dict:
    if not force_agent:
        return {"human": True}
    if mode == "manual":
        return {"manual": True}
    return {"agent": True}
""".lstrip(),
        encoding="utf-8",
    )
    (pkg / "mcp.py").write_text(
        """
def tool(**kwargs):
    return lambda fn: fn

@tool(registry="demo")
async def stepback_record(campaign_id: str, mode: str = "auto") -> dict:
    from demo.engine import run_engine
    return run_engine(campaign_id=campaign_id, force_agent=True, mode=mode)

@tool(registry="demo")
async def stepback_review(campaign_id: str) -> dict:
    return await stepback_record(campaign_id=campaign_id, mode="auto")
""".lstrip(),
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    assert "demo.mcp:stepback_record" in idx.functions
    assert "demo.mcp:stepback_review" in idx.functions
    assert "demo.engine:run_engine" in idx.functions

    rec_fn = idx.functions["demo.mcp:stepback_record"]
    assert rec_fn.local_imports["run_engine"] == "demo.engine.run_engine"
    assert any(c.callee_fqname == "demo.engine:run_engine" for c in rec_fn.call_sites)

    res = propagate_parameter_lattice(idx)
    assert "demo.engine:run_engine" in res.wrapper_callees["demo.mcp:stepback_record"]
    assert "demo.engine:run_engine" in res.wrapper_callees["demo.mcp:stepback_review"]

    # force_agent=True makes `if not force_agent:` ProvablyWrapperDead
    dead_msgs = [f.message for f in res.findings if f.reachability == "ProvablyWrapperDead"]
    assert any("ProvablyWrapperDead" in m and "run_engine" in m for m in dead_msgs)


def test_wrapper_shadow_unused_and_constant_pin(tmp_path: Path) -> None:
    """Flag unused/ignored wrapper params and wrapper-pinned constants that shadow params."""
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "engine.py").write_text(
        """
def eval_triggers(campaign_id: str, reviewer_id: str | None = None, dry_run: bool = False) -> dict:
    if dry_run:
        return {"dry": True}
    return {"ok": True, "reviewer_id": reviewer_id}
""".lstrip(),
        encoding="utf-8",
    )
    (pkg / "mcp.py").write_text(
        """
import cisternal

@cisternal.tool(registry="demo")
async def stepback_run(
    campaign_id: str,
    reviewer_id: str | None = None,  # noqa: ARG001
    dry_run: bool = False,
) -> dict:
    from demo.engine import eval_triggers
    return eval_triggers(campaign_id=campaign_id, dry_run=False)
""".lstrip(),
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    res = propagate_parameter_lattice(idx)

    shadowed = {f.param_name for f in res.findings if f.kind == "shadowed_param"}
    assert "reviewer_id" in shadowed
    assert "dry_run" in shadowed
    assert any(
        f.kind == "wrapper_pinned_dead_branch" and f.reachability == "ProvablyWrapperDead"
        for f in res.findings
    )


def test_top_widening_for_dynamic_constructs(tmp_path: Path) -> None:
    """Conservatively widen *args, **kwargs, os.environ, getattr, and dict.get to Top."""
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "dyn.py").write_text(
        """
import os

def engine_dyn(a: str = "x", b: str = "y", c: str = "z", d: str = "w") -> str:
    return a + b + c + d

def tool(**kwargs):
    return lambda fn: fn

@tool(registry="demo")
def wrapper_dyn(cfg: dict, obj: object, *args, **extra) -> str:
    v_env = os.environ.get("SOME_KEY", "fallback")
    v_get = getattr(obj, "mode", "default")
    v_dict = cfg.get("opt")
    return engine_dyn(v_env, v_get, c=v_dict, *args, **extra)
""".lstrip(),
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    res = propagate_parameter_lattice(idx)
    env = res.call_envs["demo.dyn:engine_dyn"]
    assert isinstance(env["a"], Top)
    assert isinstance(env["b"], Top)
    assert isinstance(env["c"], Top)
    assert isinstance(env["d"], Top)
    assert not any(f.kind == "wrapper_pinned_dead_branch" for f in res.findings)


def test_mixed_pinned_and_unpinned_wrappers_not_marked_dead(tmp_path: Path) -> None:
    """If wrapper2 passes dynamic Top, wrapper1's pinned constant does not make callee dead."""
    from cisternal.analysis.cfg_taint import analyze_cfg_and_taint

    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "mixed.py").write_text(
        """
def tool(**kwargs):
    return lambda fn: fn

def shared_engine(flag: bool = False) -> dict:
    if not flag:
        return {"branch": "off"}
    return {"branch": "on"}

@tool(registry="demo")
def wrapper_pinned() -> dict:
    return shared_engine(flag=True)

@tool(registry="demo")
def wrapper_dynamic(flag: bool = False) -> dict:
    return shared_engine(flag=flag)
""".lstrip(),
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    lat = propagate_parameter_lattice(idx)
    rep = analyze_cfg_and_taint(idx, lat)
    engine_nodes = [n for n in rep.codepaths if n.qualname == "shared_engine"]
    assert engine_nodes
    assert all(n.reachability != "ProvablyWrapperDead" for n in engine_nodes)


def test_subpackage_lazy_reexport_treated_as_public_api_not_wrapper_dead(tmp_path: Path) -> None:
    """Submodule function re-exported via subpackage __init__.py _SUBMODULE_MAP is public API."""
    from cisternal.analysis.cfg_taint import analyze_cfg_and_taint

    pkg = tmp_path / "src" / "demo" / "subpkg"
    pkg.mkdir(parents=True)
    (tmp_path / "src" / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text(
        """
_SUBMODULE_MAP: dict[str, str] = {
    "public_engine": ".impl",
}
__all__ = ["public_engine"]
""".lstrip(),
        encoding="utf-8",
    )
    (pkg / "impl.py").write_text(
        """
def tool(**kwargs):
    return lambda fn: fn

def public_engine(mode: str | None = None) -> str:
    if mode is not None:
        return f"custom:{mode}"
    return "default"

def internal_helper(flag: bool = False) -> str:
    if flag:
        return "yes"
    return "no"

@tool(registry="demo")
def wrapper_tool() -> tuple[str, str]:
    return (public_engine(), internal_helper(flag=False))
""".lstrip(),
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    assert "demo.subpkg.impl:public_engine" in idx.package_exports
    assert "demo.subpkg.impl:public_engine" not in idx.top_level_exports
    lat = propagate_parameter_lattice(idx)
    rep = analyze_cfg_and_taint(idx, lat)

    pub_nodes = [n for n in rep.codepaths if n.qualname == "public_engine"]
    assert pub_nodes
    assert all(n.reachability != "ProvablyWrapperDead" for n in pub_nodes)

    helper_nodes = [n for n in rep.codepaths if n.qualname == "internal_helper"]
    assert helper_nodes
    assert any(n.reachability == "ProvablyWrapperDead" for n in helper_nodes)
