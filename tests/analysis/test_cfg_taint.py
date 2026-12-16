"""Tests for FR-3: CFG guard-tree classification, invariant tagging, and scoped taint."""

from __future__ import annotations

from pathlib import Path

from cisternal.analysis.cfg_taint import analyze_cfg_and_taint
from cisternal.analysis.lattice import index_codebase, propagate_parameter_lattice


def test_read_only_write_violation_and_is_log_mode_guard(tmp_path: Path) -> None:
    """Flag read_only=True DB connection flowing to mutating SQL without not is_log_mode guard."""
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "db_ops.py").write_text(
        """
def resolve_catalog_and_db(catalog_dir, db, *, read_only: bool = True):
    return catalog_dir, db, False

def is_log_mode(cat_dir) -> bool:
    return False

def unguarded_snooze(catalog_dir, db) -> None:
    cat_dir, con, owns_db = resolve_catalog_and_db(catalog_dir, db, read_only=True)
    con.execute("INSERT INTO stepback_escalations (id) VALUES (?)", ["esc_1"])

def guarded_snooze(catalog_dir, db) -> None:
    cat_dir, con, owns_db = resolve_catalog_and_db(catalog_dir, db, read_only=True)
    if not is_log_mode(cat_dir):
        wcon = resolve_catalog_and_db(catalog_dir, db, read_only=False)
        wcon.execute("INSERT INTO stepback_escalations (id) VALUES (?)", ["esc_1"])

def guarded_same_con_snooze(catalog_dir, db) -> None:
    cat_dir, con, owns_db = resolve_catalog_and_db(catalog_dir, db, read_only=True)
    if not is_log_mode(cat_dir):
        con.execute("INSERT INTO stepback_escalations (id) VALUES (?)", ["esc_2"])
""".lstrip(),
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    lat = propagate_parameter_lattice(idx)
    rep = analyze_cfg_and_taint(idx, lat)

    ro_findings = [f for f in rep.taint_findings if f.kind == "read_only_write"]
    assert len(ro_findings) == 1
    assert ro_findings[0].qualname == "unguarded_snooze"
    assert "read_only=True" in ro_findings[0].message


def test_l3_refusal_bypass_and_safe_refusal_guard(tmp_path: Path) -> None:
    """Flag L3 agent-refusal bypasses while passing properly guarded L3 transitions."""
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "esc.py").write_text(
        """
class StepBackAgentOverrideRefusedError(Exception):
    pass

def resolve_stepback(
    campaign_id: str,
    strict_agent_refusal: bool = False,
    opened_by_kind: str = "agent",
) -> dict:
    return {"ok": True}

def unsafe_l3_resolve(current_level: int, as_human_chair: bool = False) -> dict:
    if current_level == 3:
        if as_human_chair:
            return {"ok": True, "resolved": True}
    return {"ok": False}

def safe_l3_resolve(current_level: int, agent_mode: bool = True) -> dict:
    if current_level == 3:
        if agent_mode:
            raise StepBackAgentOverrideRefusedError("Refused")
        return {"ok": True}
    return {"ok": True}

def tool(**kwargs):
    return lambda fn: fn

@tool(registry="demo")
async def bad_mcp_resolve(campaign_id: str) -> dict:
    return resolve_stepback(campaign_id, strict_agent_refusal=False)
""".lstrip(),
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    lat = propagate_parameter_lattice(idx)
    rep = analyze_cfg_and_taint(idx, lat)

    bypasses = [f for f in rep.taint_findings if f.kind == "l3_refusal_bypass"]
    bypass_qualnames = {f.qualname for f in bypasses}
    assert "unsafe_l3_resolve" in bypass_qualnames
    assert "bad_mcp_resolve" in bypass_qualnames
    assert "safe_l3_resolve" not in bypass_qualnames


def test_invariant_tag_and_cfg_reachability_classification(tmp_path: Path) -> None:
    """Classify Reachable, ProvablyWrapperDead, DataGated, UnresolvedTop and guard_class=invariant."""
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "guards.py").write_text(
        """
class StepBackAgentOverrideRefusedError(Exception):
    pass

def engine_fn(
    strict_agent_refusal: bool = False,
    runs_count: int = 0,
    obj: object | None = None,
) -> dict:
    if not strict_agent_refusal:
        return {"human_override": True}
    if runs_count < 3:
        return {"reason": "insufficient_runs"}
    if getattr(obj, "force_flag", False):
        return {"forced": True}
    raise StepBackAgentOverrideRefusedError("L3 refused")

def tool(**kwargs):
    return lambda fn: fn

@tool(registry="demo")
async def mcp_fn(runs_count: int = 0, obj: object | None = None) -> dict:
    return engine_fn(strict_agent_refusal=True, runs_count=runs_count, obj=obj)
""".lstrip(),
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    lat = propagate_parameter_lattice(idx)
    rep = analyze_cfg_and_taint(idx, lat)

    engine_nodes = [n for n in rep.codepaths if n.qualname == "engine_fn"]
    reach_set = {n.reachability for n in engine_nodes}
    assert "ProvablyWrapperDead" in reach_set
    assert "DataGated" in reach_set
    assert "UnresolvedTop" in reach_set
    assert any(
        n.guard_class == "invariant" and n.kind == "cfg_sink"
        for n in engine_nodes
    )


def test_swallowed_except_around_db_and_invariant_sinks(tmp_path: Path) -> None:
    """Flag except Exception: pass/log around DB write or invariant sinks while ignoring telemetry."""
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "swallow.py").write_text(
        """
def db_write_swallow(con, logger) -> None:
    try:
        con.execute("INSERT INTO t VALUES (1)")
    except Exception as exc:
        logger.debug("ignored: %s", exc)

def telemetry_fail_open(event) -> None:
    try:
        event("stepback.ok")
    except Exception:
        pass
""".lstrip(),
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    lat = propagate_parameter_lattice(idx)
    rep = analyze_cfg_and_taint(idx, lat)

    swallows = [f for f in rep.taint_findings if f.kind == "swallowed_except"]
    assert len(swallows) == 1
    assert swallows[0].qualname == "db_write_swallow"


def test_no_false_positives_on_to_level_tuple_except_or_replace_kwarg(tmp_path: Path) -> None:
    """to_level==3, string 'override', tuple except (ValueError, KeyError), errors='replace' are clean."""
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "clean.py").write_text(
        """
def escalate(to_level: int, dec_name: str, is_agent: bool) -> bool:
    if to_level == 3 and not is_agent:
        return True
    if dec_name in ("allow", "override"):
        return False
    return False

def safe_read(path, con) -> str:
    try:
        con.execute("SELECT 1")
        return path.read_text(encoding="utf-8", errors="replace")
    except (ValueError, KeyError):
        return ""
""".lstrip(),
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    lat = propagate_parameter_lattice(idx)
    rep = analyze_cfg_and_taint(idx, lat)
    assert rep.taint_findings == []


def test_explicit_codepath_guard_class_invariant_is_honored(tmp_path: Path) -> None:
    """Explicit guard_class='invariant' on cisternal.codepath() overrides cp_id substrings."""
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "guards.py").write_text(
        """
import cisternal

def check_floor(n: int) -> None:
    if n < 2:
        cisternal.codepath(
            "stepback.record.path_a_evidence_required",
            regime="anti_gaming",
            guard_class="invariant",
        )
        raise ValueError("floor")
""".lstrip(),
        encoding="utf-8",
    )

    idx = index_codebase(tmp_path)
    lat = propagate_parameter_lattice(idx)
    rep = analyze_cfg_and_taint(idx, lat)
    markers = [c for c in rep.codepaths if c.codepath_id == "stepback.record.path_a_evidence_required"]
    assert len(markers) == 1
    assert markers[0].guard_class == "invariant"
