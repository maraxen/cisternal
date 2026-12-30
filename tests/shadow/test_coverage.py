"""Abstentions, coverage and version counts in `shadow check` and `shadow score` (spec 261230 §4.3).

Covers AC3, AC4, AC11 and the version filter for abstentions. All records are written from
fixtures built in this file; nothing reads another project's records.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cisternal.cli import app
from cisternal.shadow.mode_state import GateCheckError, check_mode_state
from cisternal.shadow.scoring import score_feature


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def _verdict(feature: str, sk: str, verdict: bool, ts: float = 1.0, version: str | None = None) -> dict[str, Any]:
    fields: dict[str, Any] = {"feature": feature, "subject_key": sk, "verdict": verdict}
    if version is not None:
        fields["feature_version"] = version
    return {"name": "shadow.verdict", "ts": ts, "fields": fields}


def _label(feature: str, sk: str, label: bool, ts: float = 1.0) -> dict[str, Any]:
    return {
        "name": "shadow.label",
        "ts": ts,
        "fields": {"feature": feature, "subject_key": sk, "label": label, "label_source": "frozen_gold"},
    }


def _abstain(feature: str, sk: str, ts: float = 1.0, version: str | None = "4") -> dict[str, Any]:
    fields: dict[str, Any] = {"feature": feature, "subject_key": sk, "reasons": ["out_of_scope"], "stage": "advisory"}
    if version is not None:
        fields["feature_version"] = version
    return {"name": "shadow.abstain", "ts": ts, "fields": fields}


def _mode(
    tmp_path: Path,
    feature: str,
    *,
    scoring: str = "",
    promotion: str = "",
) -> Path:
    path = tmp_path / f"{feature}.toml"
    path.write_text(f"""
[feature]
name = "{feature}"
[ladder]
current_stage = "advisory"
[shadow]
writes_isolated = true
[scoring]
{scoring}
[promotion]
target_stage = "enforce"
threshold_basis = "coverage fixture"
allowed_label_sources = ["frozen_gold"]
{promotion}
""")
    return path


def _check(tmp_path: Path, mode: Path, records: list[dict[str, Any]]) -> Any:
    records_dir = tmp_path / "logs"
    records_dir.mkdir(exist_ok=True)
    _write_jsonl(records_dir / "events.jsonl", records)
    return check_mode_state(mode, records_dir=records_dir, repo_root=tmp_path)


# ---------------------------------------------------------------------------
# AC3: coverage floor blocks promotion
# ---------------------------------------------------------------------------


def test_ac3_coverage_deficit_blocks(tmp_path: Path) -> None:
    """AC3: 10 verdicts and 30 abstentions give coverage 0.25 and block min_coverage 0.5."""
    feat = "cov_deficit"
    mode = _mode(
        tmp_path, feat,
        scoring="records_abstentions = true",
        promotion="min_coverage = 0.5",
    )
    records: list[dict[str, Any]] = []
    for i in range(10):
        records.append(_verdict(feat, f"v:{i}", True, ts=float(i)))
        records.append(_label(feat, f"v:{i}", True, ts=float(i)))
    for i in range(30):
        records.append(_abstain(feat, f"a:{i}", ts=100.0 + i))

    res = _check(tmp_path, mode, records)
    assert res.promotion_permitted is False
    assert res.exit_code == 1
    assert "coverage_deficit:0.25/0.50" in res.blocking_reasons
    assert res.metrics["coverage"] == 0.25
    assert res.metrics["abstentions_total"] == 30
    assert res.metrics["verdicts_total"] == 10


def test_ac3_coverage_above_floor_does_not_block(tmp_path: Path) -> None:
    """Coverage at or above min_coverage adds no coverage reason."""
    feat = "cov_ok"
    mode = _mode(
        tmp_path, feat,
        scoring="records_abstentions = true",
        promotion="min_coverage = 0.5",
    )
    records: list[dict[str, Any]] = []
    for i in range(10):
        records.append(_verdict(feat, f"v:{i}", True, ts=float(i)))
        records.append(_label(feat, f"v:{i}", True, ts=float(i)))
    for i in range(10):
        records.append(_abstain(feat, f"a:{i}", ts=100.0 + i))

    res = _check(tmp_path, mode, records)
    assert res.metrics["coverage"] == 0.5
    assert not [r for r in res.blocking_reasons if r.startswith("coverage")]


def test_ac3_verdict_then_abstention_counts_as_abstention(tmp_path: Path) -> None:
    """AC3: a verdict followed by an abstention on the same subject counts as an abstention."""
    feat = "cov_latest_abst"
    mode = _mode(tmp_path, feat, scoring="records_abstentions = true")
    records = [
        _verdict(feat, "s:1", True, ts=1.0),
        _abstain(feat, "s:1", ts=2.0),
        _verdict(feat, "s:2", True, ts=1.0),
        _label(feat, "s:2", True, ts=1.0),
    ]
    res = _check(tmp_path, mode, records)
    assert res.metrics["verdicts_total"] == 1
    assert res.metrics["abstentions_total"] == 1
    assert res.metrics["coverage"] == 0.5


def test_ac3_abstention_then_verdict_counts_as_verdict(tmp_path: Path) -> None:
    """The reverse order: the later verdict decides the subject."""
    feat = "cov_latest_verdict"
    mode = _mode(tmp_path, feat, scoring="records_abstentions = true")
    records = [
        _abstain(feat, "s:1", ts=1.0),
        _verdict(feat, "s:1", True, ts=2.0),
        _label(feat, "s:1", True, ts=1.0),
        _abstain(feat, "s:2", ts=1.0),
    ]
    res = _check(tmp_path, mode, records)
    assert res.metrics["verdicts_total"] == 1
    assert res.metrics["abstentions_total"] == 1
    assert res.metrics["coverage"] == 0.5
    assert res.metrics["tp"] == 1


def test_abstained_subject_is_not_in_confusion_counts(tmp_path: Path) -> None:
    """A subject whose latest record is an abstention leaves the confusion counts unchanged."""
    feat = "cov_confusion"
    mode = _mode(tmp_path, feat, scoring="records_abstentions = true")
    records = [
        _verdict(feat, "s:1", True, ts=1.0),
        _label(feat, "s:1", False, ts=1.0),
        _verdict(feat, "s:2", True, ts=1.0),
        _label(feat, "s:2", False, ts=1.0),
        _verdict(feat, "s:3", True, ts=1.0),
        _label(feat, "s:3", True, ts=1.0),
        _verdict(feat, "s:3", False, ts=1.5),
        _abstain(feat, "s:3", ts=2.0),
    ]
    res = _check(tmp_path, mode, records)
    assert res.metrics["fp"] == 2
    assert res.metrics["tp"] == 0
    assert res.metrics["verdicts_total"] == 2


# ---------------------------------------------------------------------------
# AC4: coverage is "not recorded" without records_abstentions
# ---------------------------------------------------------------------------


def test_ac4_coverage_not_recorded_without_flag_blocks(tmp_path: Path) -> None:
    """AC4: without records_abstentions, coverage is not recorded and min_coverage blocks."""
    feat = "cov_flag_off"
    mode = _mode(tmp_path, feat, promotion="min_coverage = 0.5")
    records = [
        _verdict(feat, "v:1", True, ts=1.0),
        _label(feat, "v:1", True, ts=1.0),
        _abstain(feat, "a:1", ts=2.0),
    ]
    res = _check(tmp_path, mode, records)
    assert res.metrics["coverage"] is None
    assert "coverage_not_recorded" in res.blocking_reasons
    assert res.exit_code == 1


def test_ac4_coverage_not_recorded_is_never_shown_as_full(tmp_path: Path) -> None:
    """Without the flag and with no min_coverage, coverage is None, not 1.0."""
    feat = "cov_flag_off_no_floor"
    mode = _mode(tmp_path, feat)
    records = [_verdict(feat, "v:1", True, ts=1.0), _label(feat, "v:1", True, ts=1.0)]
    res = _check(tmp_path, mode, records)
    assert res.metrics["coverage"] is None
    assert not [r for r in res.blocking_reasons if "coverage" in r]


# ---------------------------------------------------------------------------
# AC11: abstentions with no verdict
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("promotion", ["", "min_coverage = 0.5"])
def test_ac11_all_abstained_with_labels_exits_1(tmp_path: Path, promotion: str) -> None:
    """AC11: abstentions and no verdict exit 1 with all_abstained, with labels present."""
    feat = "all_abst_labels"
    mode = _mode(tmp_path, feat, scoring="records_abstentions = true", promotion=promotion)
    records = [_abstain(feat, f"a:{i}", ts=float(i)) for i in range(5)]
    records.append(_label(feat, "a:0", True, ts=1.0))
    res = _check(tmp_path, mode, records)
    assert res.exit_code == 1
    assert "all_abstained" in res.blocking_reasons
    assert res.metrics["verdicts_total"] == 0
    assert res.metrics["abstentions_total"] == 5


@pytest.mark.parametrize("promotion", ["", "min_coverage = 0.5"])
def test_ac11_all_abstained_without_labels_exits_1(tmp_path: Path, promotion: str) -> None:
    """AC11: the same holds with no labels at all: exit 1, not the zero-label refusal."""
    feat = "all_abst_nolabels"
    mode = _mode(tmp_path, feat, scoring="records_abstentions = true", promotion=promotion)
    records = [_abstain(feat, f"a:{i}", ts=float(i)) for i in range(5)]
    res = _check(tmp_path, mode, records)
    assert res.exit_code == 1
    assert "all_abstained" in res.blocking_reasons


def test_zero_verdicts_and_zero_abstentions_still_refuse(tmp_path: Path) -> None:
    """With no abstentions the existing zero-verdict refusal (exit 2) is unchanged."""
    feat = "no_abst_refuse"
    mode = _mode(tmp_path, feat)
    with pytest.raises(GateCheckError) as exc_info:
        _check(tmp_path, mode, [_label(feat, "x:1", True, ts=1.0)])
    assert exc_info.value.exit_code == 2


# ---------------------------------------------------------------------------
# Version filter applies to abstentions too; dropped verdicts are counted per version
# ---------------------------------------------------------------------------


def test_version_filter_drops_abstentions_and_counts_dropped_verdicts(tmp_path: Path) -> None:
    """Abstentions of another version are dropped; dropped verdicts are counted per version."""
    feat = "ver_filter"
    mode = _mode(
        tmp_path, feat,
        scoring="records_abstentions = true",
        promotion='feature_version = "5"',
    )
    records = [
        _verdict(feat, "v:1", True, ts=1.0, version="5"),
        _label(feat, "v:1", True, ts=1.0),
        _verdict(feat, "v:2", True, ts=1.0, version="4"),
        _verdict(feat, "v:3", True, ts=1.0, version="4"),
        _abstain(feat, "a:1", ts=1.0, version="4"),
        _abstain(feat, "a:2", ts=1.0, version="5"),
    ]
    res = _check(tmp_path, mode, records)
    assert res.metrics["verdicts_total"] == 1
    assert res.metrics["abstentions_total"] == 1
    assert res.metrics["coverage"] == 0.5
    assert res.metrics["verdicts_dropped_by_version"] == {"4": 2}


def test_dropped_verdicts_by_version_are_empty_without_pin(tmp_path: Path) -> None:
    """With no feature_version pin nothing is dropped."""
    feat = "ver_nopin"
    mode = _mode(tmp_path, feat)
    records = [_verdict(feat, "v:1", True, ts=1.0, version="4"), _label(feat, "v:1", True, ts=1.0)]
    res = _check(tmp_path, mode, records)
    assert res.metrics["verdicts_dropped_by_version"] == {}


# ---------------------------------------------------------------------------
# Settings validation (load-time names, types and ranges)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scoring,promotion",
    [
        ('records_abstentions = "yes"', ""),
        ('stratum_field = ""', ""),
        ("", "min_coverage = 1.5"),
        ("", 'min_coverage = "half"'),
    ],
)
def test_bad_coverage_settings_fail_load_exit_3(tmp_path: Path, scoring: str, promotion: str) -> None:
    """Wrong types or ranges in the new settings fail loading with exit 3."""
    mode = _mode(tmp_path, "bad_settings", scoring=scoring, promotion=promotion)
    with pytest.raises(GateCheckError) as exc_info:
        check_mode_state(mode, records_dir=tmp_path, repo_root=tmp_path)
    assert exc_info.value.exit_code == 3


# ---------------------------------------------------------------------------
# score: coverage and counts; no mode file involved
# ---------------------------------------------------------------------------


def _score_records(feat: str) -> list[dict[str, Any]]:
    return [
        _verdict(feat, "v:1", True, ts=1.0),
        _label(feat, "v:1", True, ts=1.0),
        _verdict(feat, "v:2", False, ts=1.0),
        _label(feat, "v:2", True, ts=1.0),
        _abstain(feat, "a:1", ts=1.0, version=None),
        _abstain(feat, "a:2", ts=1.0, version=None),
        _abstain(feat, "a:3", ts=1.0, version=None),
    ]


def test_score_coverage_and_unchanged_counts(tmp_path: Path) -> None:
    """score reports coverage 2/5 with abstentions; confusion counts ignore abstained subjects."""
    feat = "score_cov"
    _write_jsonl(tmp_path / "events.jsonl", _score_records(feat))
    res = score_feature(feat, records_dir=tmp_path)
    assert res.abstentions_total == 3
    assert res.coverage == 0.4
    assert (res.tp, res.fp, res.tn, res.fn) == (1, 0, 0, 1)
    assert res.verdicts_total == 2


def test_score_coverage_not_recorded_without_abstentions(tmp_path: Path) -> None:
    """score: coverage is None (not recorded) when there are no abstentions."""
    feat = "score_nocov"
    _write_jsonl(tmp_path / "events.jsonl", [
        _verdict(feat, "v:1", True, ts=1.0),
        _label(feat, "v:1", True, ts=1.0),
    ])
    res = score_feature(feat, records_dir=tmp_path)
    assert res.coverage is None
    assert res.to_dict()["coverage"] is None


def test_score_cli_prints_coverage_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The score text report shows the coverage figure, or 'not recorded'."""
    feat = "score_cli"
    _write_jsonl(tmp_path / "events.jsonl", _score_records(feat))
    with pytest.raises(SystemExit):
        app(["shadow", "score", feat, "--records-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "Coverage:" in out
    assert "0.4000" in out

    _write_jsonl(tmp_path / "events.jsonl", [
        _verdict(feat, "v:1", True, ts=1.0),
        _label(feat, "v:1", True, ts=1.0),
    ])
    with pytest.raises(SystemExit):
        app(["shadow", "score", feat, "--records-dir", str(tmp_path)])
    assert "Coverage:    not recorded" in capsys.readouterr().out
