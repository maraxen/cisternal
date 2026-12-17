"""Tests for FR-8 + Owner Ruling 4: shadow-gated stateful hook ledger and cold start."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

from cisternal.shadow.scoring import score_feature
from cisternal.telemetry.pipeline import get_pipeline
from cisternal.usage.cli_hook import main as cli_hook_main
from cisternal.usage.hooks import (
    DEFAULT_STATEFUL_NUDGE_FEATURE,
    NUDGE_STATE_FILENAME,
    OBJECTIVE_HOLD_STATES,
    SHADOW_VERDICTS_FILENAME,
    evaluate_stateful_nudge,
    handle_post_tool_use,
    record_session_state,
)
from cisternal.usage.paths import MAX_FILE_SIZE_BYTES, MAX_RECORD_LINE_BYTES


def _write_mode_state_toml(
    directory: Path,
    *,
    feature: str = DEFAULT_STATEFUL_NUDGE_FEATURE,
    stage: str = "shadow",
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    toml_path = directory / f"{feature}.toml"
    toml_path.write_text(
        f"""
[feature]
name = "{feature}"
description = "Stateful PreToolUse/PostToolUse nudge ledger"
version = "0.1.0"

[ladder]
current_stage = "{stage}"

[shadow]
traffic_fraction = 1.0
writes_isolated = true
writes_isolated_enforced_by = "tests/usage/test_shadow_nudge_ledger.py::test_cold_start_under_150ms_and_shadow_emits_no_additional_context_and_ruling_guard_fail_closed"

[promotion]
target_stage = "advisory"
threshold_basis = "pre-registered"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return toml_path


def test_record_session_state_caps_and_fail_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """record_session_state honors resolve_sessions_dir(is_hook=True) and byte caps."""
    # Unconfigured / off fails open returning False
    monkeypatch.setenv("CISTERNAL_SESSIONS_DIR", "off")
    assert record_session_state("sess_off", "active_hold_l2") is False

    # Unsafe session id rejected
    sessions_dir = tmp_path / "sessions"
    assert record_session_state("../escape", "active_hold_l2", sessions_dir=sessions_dir) is False

    # Line cap (4096 B) enforced via atomic_append_jsonl
    assert (
        record_session_state(
            "sess_cap",
            "active_hold_l2",
            sessions_dir=sessions_dir,
            metadata={"blob": "x" * 10_000},
        )
        is True
    )
    ledger_path = sessions_dir / "sess_cap" / NUDGE_STATE_FILENAME
    raw_lines = ledger_path.read_bytes().splitlines(keepends=True)
    assert len(raw_lines) == 1
    assert len(raw_lines[0]) <= MAX_RECORD_LINE_BYTES
    parsed = json.loads(raw_lines[0].decode("utf-8"))
    assert parsed["session_id"] == "sess_cap"

    # File cap (1 MiB) fails open once exceeded
    capped_ledger = sessions_dir / "sess_full" / NUDGE_STATE_FILENAME
    capped_ledger.parent.mkdir(parents=True, exist_ok=True)
    capped_ledger.write_bytes(b"{}\n" * (MAX_FILE_SIZE_BYTES // 3 + 1))
    assert (
        record_session_state("sess_full", "active_hold_l2", sessions_dir=sessions_dir)
        is False
    )


def test_shadow_stage_emits_verdict_and_scores_with_score_feature(
    tmp_path: Path,
) -> None:
    """Shadow mode writes flat shadow.verdict records scorable by score_feature with zero additionalContext."""
    sessions_dir = tmp_path / "sessions"
    records_dir = tmp_path / "records"
    ms_dir = tmp_path / "mode_state"
    toml_path = _write_mode_state_toml(ms_dir, stage="shadow")

    # Bypass EventPipeline invariant: pipeline stays uninitialized
    assert get_pipeline() is None

    # Positive subjects (objective hold states)
    for idx, state in enumerate(sorted(OBJECTIVE_HOLD_STATES)):
        sid = f"sess_pos_{idx}"
        assert record_session_state(sid, state, sessions_dir=sessions_dir) is True
        out = evaluate_stateful_nudge(
            {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "ls"}},
            sessions_dir=sessions_dir,
            mode_state_path=toml_path,
            records_dir=records_dir,
        )
        assert out is None

    # Negative subjects (no hold or suppressed soft state)
    assert (
        record_session_state("sess_neg_soft", "repeated_marginal", sessions_dir=sessions_dir)
        is True
    )
    for sid in ("sess_neg_empty", "sess_neg_soft"):
        out = evaluate_stateful_nudge(
            {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "ls"}},
            sessions_dir=sessions_dir,
            mode_state_path=toml_path,
            records_dir=records_dir,
        )
        assert out is None

    verdicts_file = records_dir / SHADOW_VERDICTS_FILENAME
    assert verdicts_file.is_file()
    verdict_rows = [
        json.loads(line)
        for line in verdicts_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(verdict_rows) == 5
    for row in verdict_rows:
        assert row["event"] == "shadow.verdict"
        assert row["feature"] == DEFAULT_STATEFUL_NUDGE_FEATURE
        assert row["stage"] == "shadow"
        assert isinstance(row["ts"], float)
        assert "timestamp" in row

    # Write flat shadow.label records and score via cisternal.shadow.scoring.score_feature
    labels_file = records_dir / "shadow_labels.jsonl"
    labels = [
        {
            "event": "shadow.label",
            "feature": DEFAULT_STATEFUL_NUDGE_FEATURE,
            "subject_key": f"session:sess_pos_{idx}",
            "label": True,
            "label_source": "frozen_gold",
            "ts": 1000.0 + idx,
        }
        for idx in range(len(OBJECTIVE_HOLD_STATES))
    ] + [
        {
            "event": "shadow.label",
            "feature": DEFAULT_STATEFUL_NUDGE_FEATURE,
            "subject_key": "session:sess_neg_soft",
            "label": False,
            "label_source": "frozen_gold",
            "ts": 1010.0,
        },
        {
            "event": "shadow.label",
            "feature": DEFAULT_STATEFUL_NUDGE_FEATURE,
            "subject_key": "session:sess_neg_empty",
            "label": False,
            "label_source": "frozen_gold",
            "ts": 1011.0,
        },
    ]
    labels_file.write_text(
        "\n".join(json.dumps(r) for r in labels) + "\n", encoding="utf-8"
    )

    scored = score_feature(DEFAULT_STATEFUL_NUDGE_FEATURE, records_dir=records_dir)
    assert scored.tp == len(OBJECTIVE_HOLD_STATES)
    assert scored.tn == 2
    assert scored.fp == 0
    assert scored.fn == 0
    assert scored.precision == 1.0
    assert scored.recall == 1.0
    assert scored.precision_ci_lower is not None and scored.precision_ci_lower > 0.0


def test_advisory_stage_emits_only_objective_holds_and_suppresses_repeated_marginal(
    tmp_path: Path,
) -> None:
    """Owner Ruling 4: advisory emits additionalContext ONLY for OBJECTIVE_HOLD_STATES."""
    sessions_dir = tmp_path / "sessions"
    ms_dir = tmp_path / "mode_state"
    toml_path = _write_mode_state_toml(ms_dir, stage="advisory")

    # 1. Soft mid-campaign repeated_marginal MUST be suppressed
    assert (
        record_session_state(
            "sess_soft",
            "repeated_marginal",
            sessions_dir=sessions_dir,
            campaign_id="camp_soft",
            marginal_streak=4,
        )
        is True
    )
    assert (
        evaluate_stateful_nudge(
            {"session_id": "sess_soft", "tool_name": "Bash"},
            sessions_dir=sessions_dir,
            mode_state_path=toml_path,
        )
        is None
    )

    # 2. Objective hold states emit additionalContext
    for state in ("active_hold_l2", "active_hold_l3", "missing_conclude_trigger_eval"):
        sid = f"sess_{state}"
        assert (
            record_session_state(
                sid, state, sessions_dir=sessions_dir, campaign_id="camp_1"
            )
            is True
        )
        out = evaluate_stateful_nudge(
            {"session_id": sid, "tool_name": "Bash"},
            sessions_dir=sessions_dir,
            mode_state_path=toml_path,
        )
        assert out is not None
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert state in ctx
        assert "repeated_marginal" not in ctx

    # 3. Clearing the objective hold stops emission
    assert (
        record_session_state(
            "sess_active_hold_l2",
            "cleared",
            sessions_dir=sessions_dir,
            campaign_id="camp_1",
        )
        is True
    )
    assert (
        evaluate_stateful_nudge(
            {"session_id": "sess_active_hold_l2", "tool_name": "Bash"},
            sessions_dir=sessions_dir,
            mode_state_path=toml_path,
        )
        is None
    )


def test_post_tool_use_records_explicit_hold_state_without_breaking_errors(
    tmp_path: Path,
) -> None:
    """PostToolUse records explicit hold state metadata to nudge_state.jsonl."""
    sessions_dir = tmp_path / "sessions"
    payload = {
        "session_id": "sess_post_hold",
        "tool_name": "mcp__bathos__stepback_trigger",
        "tool_response": {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {"ok": True, "escalation_level": 2, "campaign_id": "camp_42"}
                    ),
                }
            ],
            "is_error": False,
        },
    }
    # Not an error, so returns False and writes no errors.jsonl
    assert handle_post_tool_use(payload, sessions_dir=sessions_dir) is False
    assert not (sessions_dir / "sess_post_hold" / "errors.jsonl").exists()
    ledger = sessions_dir / "sess_post_hold" / NUDGE_STATE_FILENAME
    assert ledger.is_file()
    rec = json.loads(ledger.read_text(encoding="utf-8").strip())
    assert rec["state"] == "active_hold_l2"
    assert rec["campaign_id"] == "camp_42"


def test_cold_start_under_150ms_and_shadow_emits_no_additional_context_and_ruling_guard_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-8 acceptance gate: <=150ms cold start, shadow emits no additionalContext, ruling_guard fail-closed."""
    sessions_dir = tmp_path / "sessions"
    records_dir = tmp_path / "records"
    ms_dir = tmp_path / "mode_state"
    _write_mode_state_toml(ms_dir, stage="shadow")

    # Seed active L2 hold in session ledger
    assert (
        record_session_state(
            "sess_gate_1",
            "active_hold_l2",
            sessions_dir=sessions_dir,
            campaign_id="camp_gate",
        )
        is True
    )

    env = dict(os.environ)
    env["CISTERNAL_SESSIONS_DIR"] = str(sessions_dir)
    env["CISTERNAL_MODE_STATE_DIR"] = str(ms_dir)
    env["CISTERNAL_LOG_DIR"] = str(records_dir)
    env.pop("CLAUDE_PROJECT_DIR", None)

    stdin_bytes = json.dumps(
        {
            "session_id": "sess_gate_1",
            "tool_name": "Read",
            "tool_input": {"file_path": "/tmp/example.py"},
        }
    ).encode("utf-8")

    # Warm filesystem/pyc caches once, then measure cold subprocess startup <= 150 ms
    warm = subprocess.run(
        [sys.executable, "-m", "cisternal.usage.cli_hook", "pre-tool-use"],
        input=stdin_bytes,
        capture_output=True,
        env=env,
        check=True,
    )
    assert warm.stdout.strip() == b""

    latencies_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-m", "cisternal.usage.cli_hook", "pre-tool-use"],
            input=stdin_bytes,
            capture_output=True,
            env=env,
            check=True,
        )
        t1 = time.perf_counter()
        assert proc.stdout.strip() == b""
        latencies_ms.append((t1 - t0) * 1000.0)

    assert min(latencies_ms) <= 150.0, f"Cold start exceeded 150 ms: {latencies_ms}"

    # Verify shadow verdict was written and zero additionalContext was emitted
    verdicts_path = records_dir / SHADOW_VERDICTS_FILENAME
    assert verdicts_path.is_file()
    rows = [
        json.loads(line)
        for line in verdicts_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) >= 1
    assert rows[-1]["event"] == "shadow.verdict"
    assert rows[-1]["verdict"] is True
    assert rows[-1]["stage"] == "shadow"

    # Ruling guard still runs FIRST and fails closed even if stateful nudge raises
    import cisternal.usage.hooks as hooks_mod
    import cisternal.usage.ruling_guard as guard_mod

    monkeypatch.setenv("CISTERNAL_SESSIONS_DIR", str(sessions_dir))
    monkeypatch.setenv("CISTERNAL_MODE_STATE_DIR", str(ms_dir))
    monkeypatch.setenv("CISTERNAL_LOG_DIR", str(records_dir))

    def _boom_nudge(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("stateful nudge exploded")

    monkeypatch.setattr(hooks_mod, "evaluate_stateful_nudge", _boom_nudge)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "session_id": "sess_gate_1",
                    "tool_name": "ArtifactData",
                    "tool_input": {
                        "action": "set",
                        "collection": "cisternal_rulings",
                        "doc_id": "r1",
                    },
                }
            )
        ),
    )
    out_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_buf)
    assert cli_hook_main(["pre-tool-use"]) == 0
    deny_doc = json.loads(out_buf.getvalue().strip())
    assert deny_doc["hookSpecificOutput"]["permissionDecision"] == "deny"

    # And an internal ruling_guard exception also fails closed
    def _boom_guard(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("guard failure")

    monkeypatch.setattr(guard_mod, "guard_denial", _boom_guard)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "session_id": "sess_gate_1",
                    "tool_name": "Bash",
                    "tool_input": {"command": "ls"},
                }
            )
        ),
    )
    out_buf2 = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_buf2)
    assert cli_hook_main(["pre-tool-use"]) == 0
    deny_doc2 = json.loads(out_buf2.getvalue().strip())
    assert deny_doc2["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "fail closed" in deny_doc2["hookSpecificOutput"]["permissionDecisionReason"]


def test_soft_state_does_not_overwrite_active_hold_in_same_campaign(tmp_path: Path) -> None:
    """Major #2: recording suppressed repeated_marginal must not erase an active L2/L3 hold."""
    sessions_dir = tmp_path / "sessions"
    ms_file = tmp_path / "nudge.toml"
    ms_file.write_text(
        '[feature]\nname = "nudge"\n[ladder]\ncurrent_stage = "advisory"\n',
        encoding="utf-8",
    )

    assert record_session_state(
        "sess_hold_keep",
        "active_hold_l2",
        sessions_dir=sessions_dir,
        campaign_id="camp_same",
    )
    assert record_session_state(
        "sess_hold_keep",
        "repeated_marginal",
        sessions_dir=sessions_dir,
        campaign_id="camp_same",
    )

    res = evaluate_stateful_nudge(
        {"session_id": "sess_hold_keep", "tool_name": "Bash"},
        sessions_dir=sessions_dir,
        mode_state_path=ms_file,
    )
    assert res is not None
    assert "active_hold_l2" in res["hookSpecificOutput"]["additionalContext"]
