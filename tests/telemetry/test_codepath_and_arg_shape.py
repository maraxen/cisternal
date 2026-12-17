"""Tests for codepath() and compute_arg_shape() / emit_tool_shape() (FR-5, CH-6)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import cisternal
from cisternal import init
from cisternal.telemetry import pipeline as pipeline_module
from cisternal.telemetry import self_obs as self_obs_module
from cisternal.telemetry.codepath import (
    codepath,
    compute_arg_shape,
    emit_skill_opportunity,
    emit_tool_shape,
)
from cisternal.telemetry.context import _set_git_state, mcp_request_id_var, run_uuid_var, session_id_var
from cisternal.telemetry.exporter import ShadowExporter


@pytest.fixture(autouse=True)
def cleanup_pipeline():
    yield
    import threading

    for t in threading.enumerate():
        if t.name == "cisternal-git-state-capture" and t.is_alive():
            t.join(timeout=5.0)
    if pipeline_module._global_pipeline is not None:
        pipeline_module._global_pipeline.shutdown()
        pipeline_module._global_pipeline = None
    _set_git_state(None)
    with self_obs_module._heartbeat_lock:
        self_obs_module._heartbeat_thread = None
        self_obs_module._heartbeat_owner = None
        self_obs_module._last_stat = {
            "mtime": None,
            "size": None,
            "ts": None,
            "last_growth_ts": None,
        }
        self_obs_module._jsonl_path = None


def test_codepath_returns_false_when_uninitialized() -> None:
    assert pipeline_module.get_pipeline() is None
    assert codepath("stepback.trigger.hit", regime="stepback") is False
    assert (
        emit_tool_shape(
            "stepback_run",
            compute_arg_shape({"campaign_id": "c1"}),
            "req-0",
        )
        is False
    )
    assert emit_skill_opportunity("triage-tool", opportunity="hit") is False
    with pytest.raises(ValueError, match="opportunity"):
        emit_skill_opportunity("triage-tool", opportunity="bogus")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="skill"):
        emit_skill_opportunity("   ", opportunity="miss")


def test_compute_arg_shape_no_raw_values() -> None:
    """CH-6: raw strings, paths, URLs, secrets, and nested payloads never leak."""
    secret = "sk-live-super-secret-token-999"
    secret_path = "/home/marielle/private/keys/id_ed25519"
    secret_url = "https://user:pass@internal.example/v1/token?sid=xyz"

    args: dict[str, Any] = {
        "api_key": secret,
        "workspace_root": secret_path,
        "endpoint": secret_url,
        "nested": {"deep": secret},
        "mode": "unlisted_secret_value",
        "dry_run": False,
        "count": 0,
        "optional_note": None,
    }
    shape = compute_arg_shape(args, enum_params={"mode": {"rubric", "hybrid"}})

    assert set(shape.keys()) == {
        "present_keys",
        "null_keys",
        "bool_flags",
        "enum_buckets",
        "presence_mask",
    }
    serialized = json.dumps(shape)
    assert secret not in serialized
    assert secret_path not in serialized
    assert secret_url not in serialized
    assert "unlisted_secret_value" not in serialized
    assert shape["enum_buckets"] == {"mode": "__other__"}


def test_compute_arg_shape_closed_domain_bitmask() -> None:
    """Closed-domain bitmask is deterministic, order-independent, and excludes None."""
    empty = compute_arg_shape(None)
    assert empty == {
        "present_keys": [],
        "null_keys": [],
        "bool_flags": {},
        "enum_buckets": {},
        "presence_mask": 0,
    }

    shape_a = compute_arg_shape(
        {
            "zeta": None,
            "alpha": True,
            "beta": 1,
            "gamma": "rubric",
            "delta": False,
            "empty_str": "",
        },
        enum_params={"gamma": {"rubric", "open_analysis", "hybrid"}},
    )
    shape_b = compute_arg_shape(
        {
            "gamma": "rubric",
            "delta": False,
            "empty_str": "",
            "alpha": True,
            "beta": 1,
        },
        enum_params={"gamma": {"rubric", "open_analysis", "hybrid"}},
    )

    assert shape_a["present_keys"] == ["alpha", "beta", "delta", "empty_str", "gamma"]
    assert shape_a["null_keys"] == ["zeta"]
    # Only actual bools appear in bool_flags (int 1 must NOT appear).
    assert shape_a["bool_flags"] == {"alpha": True, "delta": False}
    assert shape_a["enum_buckets"] == {"gamma": "rubric"}
    assert isinstance(shape_a["presence_mask"], int)
    assert shape_a["presence_mask"] > 0
    # Adding/removing None keys does not alter presence_mask, and key order doesn't matter.
    assert shape_a["presence_mask"] == shape_b["presence_mask"]

    # Distinct present key sets produce distinct masks.
    mask_x = compute_arg_shape({"param_x": "v"})["presence_mask"]
    mask_y = compute_arg_shape({"param_y": "v"})["presence_mask"]
    assert mask_x != mask_y


def test_codepath_and_tool_shape_producer_snapshot(tmp_path: Path) -> None:
    """Producer-thread _build_record snapshots ContextVars before later mutation."""
    shadow = ShadowExporter()
    init(log_dir=tmp_path, exporters=[shadow], heartbeat_interval=60.0)

    tok_sid = session_id_var.set("sess-producer-1")
    tok_req = mcp_request_id_var.set("mcp-req-1")
    tok_run = run_uuid_var.set("run-1")
    try:
        ok_cp = codepath(
            "stepback.escalation.l3_agent_refused",
            regime="stepback",
            guard_class="invariant",
            provenance="rig_run",
            escalation_level=3,
        )
        shape = compute_arg_shape({"force": True, "note": "sensitive"}, enum_params=None)
        ok_shape = emit_tool_shape("stepback_resolve", shape, "mcp-req-1", provenance="rig_run")
        # Mutate ContextVars immediately on producer thread after enqueueing.
        session_id_var.set("sess-mutated-after-emit")
        mcp_request_id_var.set("mcp-req-mutated")
        run_uuid_var.set("run-mutated")
    finally:
        run_uuid_var.reset(tok_run)
        mcp_request_id_var.reset(tok_req)
        session_id_var.reset(tok_sid)

    assert ok_cp is True
    assert ok_shape is True
    pipeline = pipeline_module.get_pipeline()
    assert pipeline is not None
    pipeline.shutdown(timeout=2.0)
    pipeline_module._global_pipeline = None

    cp_records = [r for r in shadow.records if r.name == "codepath.hit"]
    shape_records = [r for r in shadow.records if r.name == "mcp.tool_shape"]
    assert len(cp_records) == 1
    assert len(shape_records) == 1

    cp = cp_records[0]
    assert cp.session_id == "sess-producer-1"
    assert cp.mcp_request_id == "mcp-req-1"
    assert cp.run_uuid == "run-1"
    assert cp.fields == {
        "codepath_id": "stepback.escalation.l3_agent_refused",
        "regime": "stepback",
        "guard_class": "invariant",
        "provenance": "rig_run",
        "escalation_level": 3,
        "cwd": os.getcwd(),
    }

    sr = shape_records[0]
    assert sr.session_id == "sess-producer-1"
    assert sr.mcp_request_id == "mcp-req-1"
    assert sr.fields["tool"] == "stepback_resolve"
    assert sr.fields["request_id"] == "mcp-req-1"
    assert sr.fields["provenance"] == "rig_run"
    assert sr.fields["cwd"] == os.getcwd()
    assert sr.fields["arg_shape"]["bool_flags"] == {"force": True}
    assert "sensitive" not in json.dumps(sr.fields)


def test_codepath_and_tool_shape_explicit_cwd_and_parity_fields(tmp_path: Path) -> None:
    """Explicit cwd Path coercion and closed-domain parity attributes on mcp.tool_shape."""
    shadow = ShadowExporter()
    init(log_dir=tmp_path, exporters=[shadow], heartbeat_interval=60.0)

    ws_path = tmp_path / "workspace"
    ws_path.mkdir()

    assert codepath("stepback.cwd.explicit", cwd=ws_path) is True
    assert (
        emit_tool_shape(
            "stepback_run",
            compute_arg_shape({"campaign_id": "c1"}),
            "req-parity-1",
            cwd=ws_path,
            parity_miss=True,
            missing_params=("project_root", "dry_run"),
            dropped_params=["legacy_flag", "", "  ", "bad=raw_secret"],
            excess_spend=3,
        )
        is True
    )
    # CH-6: non-list/tuple or dict payloads for param names never leak raw values.
    assert (
        emit_tool_shape(
            "stepback_run",
            compute_arg_shape({}),
            "req-parity-2",
            missing_params={"api_key": "sk-live-secret"},  # type: ignore[arg-type]
            dropped_params=[{"nested": "sk-live-secret"}],  # type: ignore[list-item]
        )
        is True
    )

    pipeline = pipeline_module.get_pipeline()
    assert pipeline is not None
    pipeline.shutdown(timeout=2.0)
    pipeline_module._global_pipeline = None

    cp_records = [r for r in shadow.records if r.name == "codepath.hit"]
    assert len(cp_records) == 1
    assert cp_records[0].fields["cwd"] == str(ws_path)

    shape_records = [r for r in shadow.records if r.name == "mcp.tool_shape"]
    assert len(shape_records) == 2
    s1, s2 = shape_records
    assert s1.fields["cwd"] == str(ws_path)
    assert s1.fields["parity_miss"] is True
    assert s1.fields["missing_params"] == ["project_root", "dry_run"]
    assert s1.fields["dropped_params"] == ["legacy_flag"]
    assert s1.fields["excess_spend"] == 3.0
    assert isinstance(s1.fields["excess_spend"], float)

    assert "missing_params" not in s2.fields
    assert "dropped_params" not in s2.fields
    assert "sk-live-secret" not in json.dumps(s1.fields)
    assert "sk-live-secret" not in json.dumps(s2.fields)
    assert "raw_secret" not in json.dumps(s1.fields)


def test_emit_skill_opportunity_and_lazy_export(tmp_path: Path) -> None:
    """emit_skill_opportunity emits closed-domain records and validates inputs."""
    assert "emit_skill_opportunity" in cisternal.__all__
    assert cisternal.emit_skill_opportunity is emit_skill_opportunity

    shadow = ShadowExporter()
    init(log_dir=tmp_path, exporters=[shadow], heartbeat_interval=60.0)

    ws_path = tmp_path / "proj"
    ws_path.mkdir()

    assert (
        emit_skill_opportunity(
            "triage-tool",
            opportunity="hit",
            tool="stepback_run",
            provenance="rig_run",
            cwd=ws_path,
            excess_spend=0,
        )
        is True
    )
    assert emit_skill_opportunity("customizing-tools", opportunity="miss") is True

    with pytest.raises(ValueError, match="opportunity"):
        emit_skill_opportunity("triage-tool", opportunity="partial")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="skill"):
        emit_skill_opportunity("", opportunity="hit")

    pipeline = pipeline_module.get_pipeline()
    assert pipeline is not None
    pipeline.shutdown(timeout=2.0)
    pipeline_module._global_pipeline = None

    records = [r for r in shadow.records if r.name == "skill.opportunity"]
    assert len(records) == 2
    hit_rec, miss_rec = records
    assert hit_rec.fields == {
        "skill": "triage-tool",
        "skill_opportunity": "hit",
        "cwd": str(ws_path),
        "tool": "stepback_run",
        "provenance": "rig_run",
        "excess_spend": 0.0,
    }
    assert isinstance(hit_rec.fields["excess_spend"], float)
    assert miss_rec.fields == {
        "skill": "customizing-tools",
        "skill_opportunity": "miss",
        "cwd": os.getcwd(),
    }


def test_codepath_never_raises_on_emitter_error(tmp_path: Path) -> None:
    shadow = ShadowExporter()
    init(log_dir=tmp_path, exporters=[shadow], heartbeat_interval=60.0)

    with patch("cisternal.emit_event", side_effect=RuntimeError("boom")):
        assert codepath("x.y.z") is False
        assert emit_tool_shape("tool", compute_arg_shape({}), "req-1") is False
        assert emit_skill_opportunity("triage-tool", opportunity="hit") is False
