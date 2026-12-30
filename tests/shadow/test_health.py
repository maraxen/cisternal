"""Shadow health, demotion settings and `shadow override` (spec 261230 §4.2, §4.4; AC1-AC12).

Every test writes its own records and mode files under tmp_path. The invented mode
files in `fixtures/compat_mode_state/` are the only files read from the repository, for AC5.
"""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from cisternal.cli import app
from cisternal.shadow.events import write_override_record
from cisternal.shadow.health import HealthResult, health_mode_state
from cisternal.shadow.mode_state import GateCheckError, check_mode_state, load_mode_state
from cisternal.shadow.scoring import score_feature
from cisternal.telemetry.pipeline import shutdown_pipeline

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SINCE_ISO = "2027-01-15T00:00:00Z"
SINCE = datetime(2027, 1, 15, tzinfo=timezone.utc).timestamp()


@pytest.fixture(autouse=True)
def _no_pipeline() -> Any:
    shutdown_pipeline()
    yield
    shutdown_pipeline()


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")


def _v(feat: str, sk: str, verdict: bool, ts: float, version: str | None = None, **extra: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {"feature": feat, "subject_key": sk, "verdict": verdict, **extra}
    if version is not None:
        fields["feature_version"] = version
    return {"name": "shadow.verdict", "ts": ts, "fields": fields}


def _l(feat: str, sk: str, label: bool, ts: float, source: str = "frozen_gold", ruled_at: Any = None) -> dict[str, Any]:
    fields: dict[str, Any] = {"feature": feat, "subject_key": sk, "label": label, "label_source": source}
    if ruled_at is not None:
        fields["ruled_at"] = ruled_at
    return {"name": "shadow.label", "ts": ts, "fields": fields}


def _a(feat: str, sk: str, ts: float, version: str | None = "5", **extra: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {"feature": feat, "subject_key": sk, "reasons": ["out_of_scope"], "stage": "advisory", **extra}
    if version is not None:
        fields["feature_version"] = version
    return {"name": "shadow.abstain", "ts": ts, "fields": fields}


def _o(feat: str, sk: str, kind: str, ts: float, version: str | None = None) -> dict[str, Any]:
    fields: dict[str, Any] = {"feature": feat, "subject_key": sk, "kind": kind, "reason": "test", "actor": "owner"}
    if version is not None:
        fields["feature_version"] = version
    return {"name": "shadow.override", "ts": ts, "fields": fields}


def _mode(
    tmp_path: Path,
    feat: str = "h",
    *,
    stage: str = "advisory",
    ladder: str = "",
    scoring: str = "",
    promotion: str = "",
    demotion: str | None = None,
    text: str | None = None,
) -> Path:
    """A mode file. `text` replaces the whole body when a test needs an exact layout."""
    if text is None:
        lines = [
            "[feature]",
            f'name = "{feat}"',
            "[ladder]",
            f'current_stage = "{stage}"',
            ladder,
            "[shadow]",
            "writes_isolated = true",
            "[scoring]",
            scoring,
            "[promotion]",
            'target_stage = "enforce"',
            'threshold_basis = "health fixture"',
            'allowed_label_sources = ["frozen_gold", "owner_confirmed", "at_work"]',
            promotion,
        ]
        if demotion is not None:
            lines += ["[demotion]", demotion]
        text = "\n".join(lines) + "\n"
    path = tmp_path / f"{feat}.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _run(tmp_path: Path, mode: Path, records: list[dict[str, Any]]) -> HealthResult:
    records_dir = tmp_path / "logs"
    records_dir.mkdir(exist_ok=True)
    _write_jsonl(records_dir / "events.jsonl", records)
    return health_mode_state(mode, records_dir=records_dir, repo_root=tmp_path)


def _ladder(since: bool = True, proven: str | None = None) -> str:
    lines = []
    if since:
        lines.append(f'stage_since = "{SINCE_ISO}"')
    if proven is not None:
        lines.append(f'proven_version = "{proven}"')
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Load-time checks: names, types and ranges only (spec 4.2)
# ---------------------------------------------------------------------------


def test_load_accepts_full_demotion_settings(tmp_path: Path) -> None:
    """All new keys with valid types and ranges load."""
    mode = _mode(
        tmp_path,
        ladder=_ladder(proven="4"),
        scoring="records_abstentions = true\nstratum_field = \"project\"",
        promotion='feature_version = "4"',
        demotion=(
            'fallback_stage = "shadow"\nrestores = 1\noverrides = 2\nmin_labels = 15\n'
            'min_precision = 0.75\nmax_fp_rate = 0.10\nmin_coverage = 0.4\nthreshold_basis = "t"'
        ),
    )
    data = load_mode_state(mode)
    assert data["demotion"]["restores"] == 1
    assert data["ladder"]["proven_version"] == "4"


def test_load_accepts_local_datetime_stage_since(tmp_path: Path) -> None:
    """A TOML datetime is accepted at load; health judges whether it has a zone."""
    mode = _mode(tmp_path, ladder="stage_since = 2027-01-15T00:00:00")
    assert load_mode_state(mode)["ladder"]["stage_since"] is not None


@pytest.mark.parametrize(
    "ladder,demotion",
    [
        ("", "restores = 0\nthreshold_basis = \"t\""),
        ("", 'restores = "2"\nthreshold_basis = "t"'),
        ("", 'fallback_stage = "bogus"\nrestores = 1\nthreshold_basis = "t"'),
        ("", "min_precision = 1.5\nthreshold_basis = \"t\""),
        ("", "min_precison = 0.5\nthreshold_basis = \"t\""),
        ("", "restores = 1\nthreshold_basis = 3"),
        ('stage_since = 12', ""),
        ('stage_since = 2027-01-15', ""),
        ('proven_version = 4', ""),
        ('proven_version = "  "', ""),
    ],
)
def test_load_rejects_bad_types_and_ranges_exit_3(tmp_path: Path, ladder: str, demotion: str) -> None:
    """Wrong names, types or ranges still fail loading with exit 3."""
    mode = _mode(tmp_path, ladder=ladder, demotion=demotion or None)
    with pytest.raises(GateCheckError) as exc_info:
        load_mode_state(mode)
    assert exc_info.value.exit_code == 3


def test_demotion_mistakes_load_and_check_is_unchanged(tmp_path: Path) -> None:
    """A stricter demotion threshold still loads, and check gives the same result without it."""
    promo = "min_precision = 0.80\nfeature_version = \"4\""
    bare = _mode(tmp_path, feat="bare", ladder=_ladder(proven="4"), promotion=promo)
    with_demotion = _mode(
        tmp_path, feat="withdem", ladder=_ladder(proven="4"), promotion=promo,
        demotion='min_precision = 0.95\nmin_labels = 1\nthreshold_basis = "t"',
    )
    records: list[dict[str, Any]] = []
    for feat in ("bare", "withdem"):
        records += [
            _v(feat, "s:1", True, 1.0, version="4"),
            _l(feat, "s:1", True, 1.0),
            _v(feat, "s:2", False, 1.0, version="4"),
            _l(feat, "s:2", True, 1.0),
        ]
    records_dir = tmp_path / "logs"
    records_dir.mkdir()
    _write_jsonl(records_dir / "events.jsonl", records)
    a = check_mode_state(bare, records_dir=records_dir, repo_root=tmp_path)
    b = check_mode_state(with_demotion, records_dir=records_dir, repo_root=tmp_path)
    assert (a.exit_code, a.blocking_reasons) == (b.exit_code, b.blocking_reasons)


# ---------------------------------------------------------------------------
# Health config checks (spec 4.2): exit 3 at advisory or enforce only
# ---------------------------------------------------------------------------


def test_ac10_demotion_without_stage_since_loads_check_works_health_exits_3(tmp_path: Path) -> None:
    """AC10: [demotion] without stage_since loads, check works, health 3 at advisory and 2 at shadow."""
    demotion = 'restores = 1\nthreshold_basis = "t"'
    records = [_v("h", "s:1", True, 1.0, version="5"), _l("h", "s:1", True, 1.0)]
    advisory = _mode(tmp_path, demotion=demotion)
    records_dir = tmp_path / "logs"
    records_dir.mkdir()
    _write_jsonl(records_dir / "events.jsonl", records)
    check_mode_state(advisory, records_dir=records_dir, repo_root=tmp_path)  # must not raise
    assert _run(tmp_path, advisory, records).exit_code == 3

    shadow = _mode(tmp_path, feat="sh", stage="shadow", demotion=demotion)
    assert _run(tmp_path, shadow, records).exit_code == 2


def test_ac10_naive_stage_since_is_a_config_error(tmp_path: Path) -> None:
    """AC10: a stage_since with no timezone exits 3 at advisory."""
    mode = _mode(tmp_path, ladder='stage_since = "2027-01-15T00:00:00"', demotion='restores = 1\nthreshold_basis = "t"')
    assert _run(tmp_path, mode, [_v("h", "s:1", True, 1.0), _l("h", "s:1", True, 1.0)]).exit_code == 3


def test_ac10_pinned_version_without_proven_version_is_a_config_error(tmp_path: Path) -> None:
    """AC10: [demotion] with a pinned version and no proven_version exits 3 at advisory."""
    mode = _mode(
        tmp_path,
        ladder=_ladder(proven=None),
        promotion='feature_version = "4"',
        demotion='restores = 1\nthreshold_basis = "t"',
    )
    result = _run(tmp_path, mode, [_v("h", "s:1", True, 1.0, version="4"), _l("h", "s:1", True, 1.0)])
    assert result.exit_code == 3
    assert any("proven_version" in e for e in result.config_errors)


@pytest.mark.parametrize(
    "promotion,demotion",
    [
        ("min_precision = 0.80", "min_precision = 0.90\nmin_labels = 5"),
        ("max_fp_rate = 0.10", "max_fp_rate = 0.05\nmin_labels = 5"),
        ("min_coverage = 0.5", "min_coverage = 0.6"),
    ],
)
def test_demotion_limit_stricter_than_promotion_is_a_config_error(
    tmp_path: Path, promotion: str, demotion: str
) -> None:
    """A demotion limit may not be stricter than its promotion counterpart (spec 4.2)."""
    mode = _mode(
        tmp_path,
        ladder=_ladder(proven="4"),
        scoring="records_abstentions = true",
        promotion=promotion,
        demotion=demotion + '\nthreshold_basis = "t"',
    )
    result = _run(tmp_path, mode, [_v("h", "s:1", True, 1.0, version="4"), _l("h", "s:1", True, 1.0)])
    assert result.exit_code == 3


def test_demotion_fallback_must_be_below_current_stage(tmp_path: Path) -> None:
    """fallback_stage equal to current_stage is a config error."""
    mode = _mode(tmp_path, demotion='fallback_stage = "advisory"\nrestores = 1\nthreshold_basis = "t"', ladder=_ladder())
    assert _run(tmp_path, mode, [_v("h", "s:1", True, 1.0), _l("h", "s:1", True, 1.0)]).exit_code == 3


@pytest.mark.parametrize("min_labels", ["", "min_labels = 0"])
def test_rate_limit_needs_min_labels_of_one_or_more(tmp_path: Path, min_labels: str) -> None:
    """A rate limit without a positive min_labels is a config error."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion=f'min_precision = 0.5\n{min_labels}\nthreshold_basis = "t"')
    assert _run(tmp_path, mode, [_v("h", "s:1", True, 1.0), _l("h", "s:1", True, 1.0)]).exit_code == 3


def test_demotion_needs_a_limit_and_a_threshold_basis(tmp_path: Path) -> None:
    """[demotion] with no limit, or with no threshold_basis, exits 3."""
    no_limit = _mode(tmp_path, feat="nolimit", ladder=_ladder(), demotion='threshold_basis = "t"')
    no_basis = _mode(tmp_path, feat="nobasis", ladder=_ladder(), demotion="restores = 1")
    records = [_v("nolimit", "s:1", True, 1.0), _l("nolimit", "s:1", True, 1.0)]
    assert _run(tmp_path, no_limit, records).exit_code == 3
    assert _run(tmp_path, no_basis, [_v("nobasis", "s:1", True, 1.0), _l("nobasis", "s:1", True, 1.0)]).exit_code == 3


# ---------------------------------------------------------------------------
# Exit table (spec 4.4)
# ---------------------------------------------------------------------------


def test_exit_2_not_promoted_at_shadow_and_without_demotion(tmp_path: Path) -> None:
    """AC7: health exits 2 at shadow, and at advisory without [demotion] and records."""
    records = [_v("h", "s:1", True, SINCE + 1), _l("h", "s:1", True, SINCE + 1)]
    shadow = _mode(tmp_path, stage="shadow", ladder=_ladder(), demotion='restores = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, shadow, records)
    assert result.exit_code == 2
    assert result.reason == "not_promoted"

    no_demotion = _mode(tmp_path, feat="nodem", ladder=_ladder())
    result = _run(tmp_path, no_demotion, [_v("nodem", "s:1", True, SINCE + 1), _l("nodem", "s:1", True, SINCE + 1)])
    assert result.exit_code == 2
    assert result.reason == "no_demotion_rules"


def test_exit_2_no_records_when_window_is_empty(tmp_path: Path) -> None:
    """No counted verdict, abstention, override or restore: exit 2 no_records."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='restores = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, [_v("h", "s:1", True, SINCE - 100), _l("h", "s:1", True, SINCE - 100)])
    assert result.exit_code == 2
    assert result.reason == "no_records"


def test_exit_0_when_nothing_fires_and_unevaluated_rules_are_listed(tmp_path: Path) -> None:
    """Rule 6: no rule fired; a rule without enough labels is listed as not evaluated, not passed."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='max_fp_rate = 0.2\nmin_labels = 15\nthreshold_basis = "t"')
    records = [_v("h", f"s:{i}", True, SINCE + i) for i in range(3)] + [
        _l("h", "s:0", False, SINCE + 1), _l("h", "s:1", True, SINCE + 1),
    ]
    result = _run(tmp_path, mode, records)
    assert result.exit_code == 0
    assert result.fired == []
    assert "fp_rate: 1/15 labels" in result.not_evaluated


def test_rule_without_enough_labels_is_never_reported_as_passed(tmp_path: Path) -> None:
    """A rate with too few labels appears in not_evaluated and nowhere else."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='min_precision = 0.9\nmin_labels = 15\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, [_v("h", "s:1", True, SINCE + 1), _l("h", "s:1", True, SINCE + 1)])
    assert result.fired == []
    assert "precision: 1/15 labels" in result.not_evaluated


# ---------------------------------------------------------------------------
# AC1: precision since promotion, with and without enough new labels
# ---------------------------------------------------------------------------


def _ac1_records() -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for i in range(20):  # before stage_since: 20 TP and 20 TN, labels too
        records.append(_v("h", f"tp:{i}", True, SINCE - 1000 + i, version="4"))
        records.append(_l("h", f"tp:{i}", True, SINCE - 1000 + i))
        records.append(_v("h", f"tn:{i}", False, SINCE - 1000 + i, version="4"))
        records.append(_l("h", f"tn:{i}", False, SINCE - 1000 + i))
    for i in range(8):  # after stage_since: 8 false positives, newly labelled
        records.append(_v("h", f"fp:{i}", True, SINCE + 10 + i, version="4"))
        records.append(_l("h", f"fp:{i}", False, SINCE + 10 + i))
    return records


def test_ac1_precision_fires_with_eight_new_labels(tmp_path: Path) -> None:
    """AC1: 8 new false positives with min_labels 8 fire min_precision 0.75."""
    mode = _mode(
        tmp_path, ladder=_ladder(proven="4"),
        demotion='min_precision = 0.75\nmin_labels = 8\nthreshold_basis = "t"',
    )
    result = _run(tmp_path, mode, _ac1_records())
    assert result.exit_code == 1
    assert "precision:0.00/0.75" in result.fired


def test_ac1_precision_not_evaluated_with_min_labels_15(tmp_path: Path) -> None:
    """AC1: with min_labels 15 precision is not evaluated (8/15), exit 0."""
    mode = _mode(
        tmp_path, ladder=_ladder(proven="4"),
        demotion='min_precision = 0.75\nmin_labels = 15\nthreshold_basis = "t"',
    )
    result = _run(tmp_path, mode, _ac1_records())
    assert result.exit_code == 0
    assert result.fired == []
    assert "precision: 8/15 labels" in result.not_evaluated


def test_ac1_score_counts_are_unchanged_by_health_window(tmp_path: Path) -> None:
    """AC1: score reads the whole record set, as before; the window is health's business."""
    records_dir = tmp_path / "logs"
    records_dir.mkdir()
    _write_jsonl(records_dir / "events.jsonl", _ac1_records())
    res = score_feature("h", records_dir=records_dir)
    assert (res.tp, res.fp, res.tn, res.fn) == (20, 8, 20, 0)


# ---------------------------------------------------------------------------
# AC2: restores and overrides
# ---------------------------------------------------------------------------


def test_ac2_one_restore_fires_with_no_verdicts(tmp_path: Path) -> None:
    """AC2: one restore fires restores = 1 when there are no verdicts."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='restores = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, [_o("h", "s:1", "restore", SINCE + 5)])
    assert result.exit_code == 1
    assert "restores:1/1" in result.fired


@pytest.mark.parametrize(
    "restore_version,verdict_version,proven",
    [
        ("4", "4", "5"),   # restore and verdicts from a version other than the proven one
        (None, "5", "5"),  # restore with no version at all
    ],
)
def test_ac2_one_restore_fires_with_different_or_missing_version(
    tmp_path: Path, restore_version: str | None, verdict_version: str, proven: str
) -> None:
    """AC2: a restore counts whatever version it came from."""
    mode = _mode(tmp_path, ladder=_ladder(proven=proven), demotion='restores = 1\nthreshold_basis = "t"')
    records = [
        _v("h", "s:2", True, SINCE + 1, version=verdict_version),
        _l("h", "s:2", True, SINCE + 1),
        _o("h", "s:1", "restore", SINCE + 5, version=restore_version),
    ]
    result = _run(tmp_path, mode, records)
    assert result.exit_code == 1
    assert "restores:1/1" in result.fired


def test_ac2_restore_before_stage_since_counts_for_nothing(tmp_path: Path) -> None:
    """AC2: a restore made before stage_since leaves the window empty: exit 2."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='restores = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, [_o("h", "s:1", "restore", SINCE - 5)])
    assert result.exit_code == 2
    assert result.reason == "no_records"
    assert result.metrics["restores"] == 0


def test_ac2_same_override_logged_twice_counts_once(tmp_path: Path) -> None:
    """AC2: the same subject and kind logged twice counts once."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='restores = 2\nthreshold_basis = "t"')
    records = [_o("h", "s:1", "restore", SINCE + 5), _o("h", "s:1", "restore", SINCE + 6)]
    result = _run(tmp_path, mode, records)
    assert result.metrics["restores"] == 1
    assert result.fired == []
    assert result.exit_code == 0


def test_override_and_restore_on_one_subject_count_separately(tmp_path: Path) -> None:
    """One subject with an override and a restore is one of each."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='overrides = 2\nthreshold_basis = "t"')
    records = [_o("h", "s:1", "override", SINCE + 5), _o("h", "s:1", "restore", SINCE + 6)]
    result = _run(tmp_path, mode, records)
    assert result.metrics["overrides"] == 1
    assert result.metrics["restores"] == 1
    assert result.fired == []


def test_two_overrides_fire_overrides_limit(tmp_path: Path) -> None:
    """Two overrides on different subjects fire overrides = 2."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='overrides = 2\nthreshold_basis = "t"')
    records = [_o("h", "s:1", "override", SINCE + 5), _o("h", "s:2", "override", SINCE + 6)]
    result = _run(tmp_path, mode, records)
    assert result.exit_code == 1
    assert "overrides:2/2" in result.fired


def test_overrides_count_across_versions(tmp_path: Path) -> None:
    """Overrides ignore the proven version: an action by version 4 undone under version 5 counts."""
    mode = _mode(tmp_path, ladder=_ladder(proven="5"), demotion='restores = 1\nthreshold_basis = "t"')
    records = [_v("h", "s:9", True, SINCE + 1, version="5"), _l("h", "s:9", True, SINCE + 1),
               _o("h", "s:1", "restore", SINCE + 5, version="4")]
    result = _run(tmp_path, mode, records)
    assert "restores:1/1" in result.fired


def test_overrides_ever_recorded_flag_is_reported(tmp_path: Path) -> None:
    """R3: the report says whether any override was ever recorded, even outside the window."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='restores = 1\nthreshold_basis = "t"')
    records = [_o("h", "s:1", "restore", SINCE - 50), _v("h", "s:9", True, SINCE + 1), _l("h", "s:9", True, SINCE + 1)]
    result = _run(tmp_path, mode, records)
    assert result.metrics["overrides_ever_recorded"] is True
    assert result.metrics["restores"] == 0
    assert result.exit_code == 0


# ---------------------------------------------------------------------------
# AC6: only labels made since stage_since count towards min_labels
# ---------------------------------------------------------------------------


def _false_positives(ruled_at: Any = None, label_ts: float = SINCE - 50, verdict_ts: float = SINCE + 10) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for i in range(10):
        records.append(_v("h", f"s:{i}", True, verdict_ts + i))
        records.append(_l("h", f"s:{i}", False, label_ts + i, ruled_at=ruled_at))
    return records


def test_ac6_new_verdicts_on_older_labels_do_not_count(tmp_path: Path) -> None:
    """AC6: new verdicts whose labels are older than stage_since give no new labels."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='min_precision = 0.5\nmin_labels = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, _false_positives())
    assert result.metrics["labels_new"] == 0
    assert "precision: 0/1 labels" in result.not_evaluated
    assert result.fired == []


def test_ac6_old_ruling_imported_after_stage_since_does_not_count(tmp_path: Path) -> None:
    """AC6: an old ruling imported later has an import time after stage_since but an old ruled_at."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='min_precision = 0.5\nmin_labels = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, _false_positives(ruled_at="2026-06-01T00:00:00Z", label_ts=SINCE + 50))
    assert result.metrics["labels_new"] == 0
    assert "precision: 0/1 labels" in result.not_evaluated


def test_ruled_at_decides_when_it_is_readable(tmp_path: Path) -> None:
    """A label imported late counts when its ruled_at is inside the window."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='min_precision = 0.5\nmin_labels = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, _false_positives(ruled_at="2027-02-01T00:00:00Z"))
    assert result.metrics["labels_new"] == 10
    assert result.fired == ["precision:0.00/0.50"]


def test_unreadable_ruled_at_falls_back_to_record_time(tmp_path: Path) -> None:
    """A ruled_at that cannot be read uses the record time, which is inside the window here."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='min_precision = 0.5\nmin_labels = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, _false_positives(ruled_at="not a date", label_ts=SINCE + 50))
    assert result.metrics["labels_new"] == 10


# ---------------------------------------------------------------------------
# AC5: mode files without the new settings load and check as before
# ---------------------------------------------------------------------------


def _golden_loader() -> Any:
    spec = importlib.util.spec_from_file_location("compat_records", FIXTURES / "compat_records.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ac5_old_mode_files_load_and_check_matches_baseline(tmp_path: Path) -> None:
    """AC5: each file loads, and check gives the exit code and reasons recorded from release 0.2.2."""
    mod = _golden_loader()
    files = mod.mode_files()
    assert len(files) == 8
    golden = json.loads((FIXTURES / "compat_check_golden.json").read_text(encoding="utf-8"))
    assert sorted(golden) == [f.name for f in files]

    records_dir = tmp_path / "logs"
    mod.write_events(records_dir)
    mismatches = []
    for f in files:
        res = check_mode_state(f, records_dir=records_dir, repo_root=tmp_path)
        m = res.metrics
        row = [res.exit_code, m["tp"], m["fp"], m["tn"], m["fn"], m["verdicts_total"], m["labels_total"], res.blocking_reasons]
        if row != golden[f.name]:
            mismatches.append((f.name, row, golden[f.name]))
    assert mismatches == []


def test_ac5_old_mode_files_have_no_new_settings() -> None:
    """AC5: the files really are old-style: none uses a new setting."""
    mod = _golden_loader()
    for f in mod.mode_files():
        data = load_mode_state(f)
        assert "demotion" not in data
        assert "stage_since" not in data.get("ladder", {})


# ---------------------------------------------------------------------------
# AC8: limits a project kept in comments can be expressed
# ---------------------------------------------------------------------------


def test_ac8_count_and_coverage_limits_can_be_expressed(tmp_path: Path) -> None:
    """AC8: restores, overrides and a coverage floor work together without a rate limit."""
    mode = _mode(
        tmp_path,
        ladder=_ladder(proven="0.1.0"),
        scoring="records_abstentions = true",
        promotion='feature_version = "0.1.0"\nmin_coverage = 0.5',
        demotion='restores = 1\noverrides = 2\nmin_coverage = 0.5\nthreshold_basis = "t"',
    )
    result = _run(tmp_path, mode, [_v("h", "s:1", True, SINCE + 1, version="0.1.0")])
    assert (result.exit_code, result.config_errors, result.fired) == (0, [], [])


# ---------------------------------------------------------------------------
# AC9: an unproven new version blocks health until proven_version says otherwise
# ---------------------------------------------------------------------------


def _v10_records() -> list[dict[str, Any]]:
    return [
        _v("h", "s:1", True, 100.0, version="4"),
        _l("h", "s:1", True, 100.0),
        _v("h", "s:2", True, 200.0, version="5"),
        _v("h", "s:3", False, 210.0, version="5"),
        _l("h", "s:3", False, 210.0),
    ]


def test_ac9_unproven_version_exits_1_without_stage_since(tmp_path: Path) -> None:
    """AC9: pin 4, newest verdicts 5, no stage_since: exit 1 as unproven."""
    mode = _mode(tmp_path, promotion='feature_version = "4"')
    result = _run(tmp_path, mode, _v10_records())
    assert result.exit_code == 1
    assert "unproven_version:5/proven:4" in result.fired


def test_ac9_changing_only_the_pin_does_not_clear_it(tmp_path: Path) -> None:
    """AC9: pin 5 while proven_version stays 4 still exits 1."""
    mode = _mode(tmp_path, ladder=_ladder(proven="4"), promotion='feature_version = "5"')
    result = _run(tmp_path, mode, _v10_records())
    assert result.exit_code == 1
    assert "unproven_version:5/proven:4" in result.fired


def test_ac9_setting_proven_version_clears_it(tmp_path: Path) -> None:
    """AC9: proven_version 5 clears the rule."""
    mode = _mode(tmp_path, ladder=_ladder(proven="5"), promotion='feature_version = "5"')
    result = _run(tmp_path, mode, _v10_records())
    assert not any(r.startswith("unproven_version") for r in result.fired)
    assert result.exit_code == 2  # no [demotion] table, nothing fired


def test_unproven_version_fires_alongside_a_valid_demotion_table(tmp_path: Path) -> None:
    """The version rule is not switched off by a valid [demotion] table."""
    mode = _mode(
        tmp_path, ladder=_ladder(proven="4"), promotion='feature_version = "4"',
        demotion='restores = 1\nthreshold_basis = "t"',
    )
    result = _run(tmp_path, mode, _v10_records())
    assert result.exit_code == 1
    assert "unproven_version:5/proven:4" in result.fired


def test_unproven_version_not_evaluated_without_any_version(tmp_path: Path) -> None:
    """With no proven version at all the rule is listed as not evaluated."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='restores = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, _v10_records())
    assert any(n.startswith("unproven_version") for n in result.not_evaluated)


# ---------------------------------------------------------------------------
# Other rules and figures
# ---------------------------------------------------------------------------


def test_fp_rate_fires_on_new_labels(tmp_path: Path) -> None:
    """max_fp_rate fires on the point estimate once there are enough negative labels."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='max_fp_rate = 0.1\nmin_labels = 2\nthreshold_basis = "t"')
    records = [_v("h", "s:1", True, SINCE + 1), _l("h", "s:1", False, SINCE + 1),
               _v("h", "s:2", True, SINCE + 1), _l("h", "s:2", False, SINCE + 1)]
    result = _run(tmp_path, mode, records)
    assert "fp_rate:1.00/0.10" in result.fired


def test_coverage_rule_fires_and_is_not_recorded_without_the_flag(tmp_path: Path) -> None:
    """min_coverage in [demotion]: fires with abstentions, and is not evaluated without records_abstentions."""
    mode = _mode(tmp_path, ladder=_ladder(), scoring="records_abstentions = true",
                 demotion='min_coverage = 0.4\nthreshold_basis = "t"')
    records = [_v("h", "s:1", True, SINCE + 1), _l("h", "s:1", True, SINCE + 1)] + [
        _a("h", f"a:{i}", SINCE + 2 + i) for i in range(3)
    ]
    result = _run(tmp_path, mode, records)
    assert "coverage:0.25/0.40" in result.fired

    flagless = _mode(tmp_path, feat="flagless", ladder=_ladder(), demotion='min_coverage = 0.4\nthreshold_basis = "t"')
    result2 = _run(tmp_path, flagless, [_v("flagless", "s:1", True, SINCE + 1), _l("flagless", "s:1", True, SINCE + 1)])
    assert "coverage: not recorded" in result2.not_evaluated


def test_stratum_figures_are_shown_and_never_block(tmp_path: Path) -> None:
    """D3: a weak stratum is shown separately and does not fire a rule."""
    mode = _mode(tmp_path, ladder=_ladder(), scoring='stratum_field = "project"',
                 demotion='min_precision = 0.6\nmin_labels = 1\nthreshold_basis = "t"')
    records: list[dict[str, Any]] = []
    for i in range(10):
        records.append(_v("h", f"a:{i}", True, SINCE + i, project="A"))
        records.append(_l("h", f"a:{i}", True, SINCE + i))
    for i in range(4):
        records.append(_v("h", f"b:{i}", True, SINCE + i, project="B"))
        records.append(_l("h", f"b:{i}", False, SINCE + i))
    result = _run(tmp_path, mode, records)
    assert result.exit_code == 0
    assert result.metrics["strata"]["B"]["precision"] == 0.0
    assert result.metrics["strata"]["A"]["precision"] == 1.0


def test_verdict_counts_per_version_are_reported(tmp_path: Path) -> None:
    """Counts per version are printed for every verdict record, before the version filter."""
    mode = _mode(tmp_path, ladder=_ladder(proven="5"), demotion='restores = 9\nthreshold_basis = "t"')
    records = [_v("h", "s:1", True, SINCE + 1, version="5"), _v("h", "s:2", True, SINCE + 2, version="4")]
    result = _run(tmp_path, mode, records)
    assert result.metrics["verdicts_by_version"] == {"4": 1, "5": 1}


# ---------------------------------------------------------------------------
# AC12: `shadow override` writes a record that health counts
# ---------------------------------------------------------------------------


def test_ac12_override_command_writes_a_record_health_counts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """AC12: a written override is counted by health."""
    mode = _mode(tmp_path, ladder='stage_since = "2020-01-01T00:00:00Z"', demotion='restores = 1\nthreshold_basis = "t"')
    records_dir = tmp_path / "logs"
    records_dir.mkdir()
    with pytest.raises(SystemExit) as exit_info:
        app(["shadow", "override", "h", "s:1", "--kind", "restore", "--reason", "undone", "--actor", "owner",
             "--records-dir", str(records_dir)])
    shutdown_pipeline()
    assert exit_info.value.code == 0
    assert '"written": true' in capsys.readouterr().out
    result = health_mode_state(mode, records_dir=records_dir, repo_root=tmp_path)
    assert result.metrics["restores"] == 1
    assert "restores:1/1" in result.fired


def test_ac12_override_command_exits_1_when_nothing_is_written(tmp_path: Path) -> None:
    """AC12: an unknown kind writes nothing and exits 1."""
    records_dir = tmp_path / "logs"
    records_dir.mkdir()
    with pytest.raises(SystemExit) as exit_info:
        app(["shadow", "override", "h", "s:1", "--kind", "undo", "--reason", "x", "--actor", "owner",
             "--records-dir", str(records_dir)])
    shutdown_pipeline()
    assert exit_info.value.code == 1
    written = [p for p in records_dir.glob("*.jsonl*") if "shadow.override" in p.read_text(encoding="utf-8")]
    assert written == []


# ---------------------------------------------------------------------------
# Read-only and output
# ---------------------------------------------------------------------------


def test_health_never_changes_the_mode_file(tmp_path: Path) -> None:
    """health reads the mode file and writes nothing next to it."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='restores = 1\nthreshold_basis = "t"')
    (tmp_path / "logs").mkdir()
    before = mode.read_bytes()
    names_before = sorted(p.name for p in tmp_path.iterdir())
    _run(tmp_path, mode, [_o("h", "s:1", "restore", SINCE + 5)])
    assert mode.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == names_before


def test_health_cli_json_has_the_report_keys(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """--json carries exit code, reason, fired rules, not-evaluated rules and metrics."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='restores = 1\nthreshold_basis = "t"')
    records_dir = tmp_path / "logs"
    records_dir.mkdir()
    _write_jsonl(records_dir / "events.jsonl", [_o("h", "s:1", "restore", SINCE + 5)])
    with pytest.raises(SystemExit) as exit_info:
        app(["shadow", "health", str(mode), "--records-dir", str(records_dir), "--json"])
    assert exit_info.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == 1
    assert payload["fired"] == ["restores:1/1"]
    assert set(payload) >= {"feature", "current_stage", "reason", "config_errors", "fired", "not_evaluated", "metrics"}


def test_health_cli_text_lists_biased_label_warning(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """R2: the text report says labels made after promotion can be biased."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='restores = 1\nthreshold_basis = "t"')
    records_dir = tmp_path / "logs"
    records_dir.mkdir()
    _write_jsonl(records_dir / "events.jsonl", [_v("h", "s:1", True, SINCE + 1), _l("h", "s:1", True, SINCE + 1)])
    with pytest.raises(SystemExit) as exit_info:
        app(["shadow", "health", str(mode), "--records-dir", str(records_dir)])
    assert exit_info.value.code == 0
    assert "biased" in capsys.readouterr().out


def test_health_result_to_dict_matches_cli_keys(tmp_path: Path) -> None:
    """to_dict has the keys the CLI prints."""
    mode = _mode(tmp_path, ladder=_ladder(), demotion='restores = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, [_o("h", "s:1", "restore", SINCE + 5)])
    assert set(result.to_dict()) == {
        "feature", "current_stage", "exit_code", "reason", "config_errors", "fired", "not_evaluated", "metrics",
    }


# ---------------------------------------------------------------------------
# Limits, coverage and labels at the edges
# ---------------------------------------------------------------------------


def test_a_value_equal_to_its_limit_does_not_fire(tmp_path: Path) -> None:
    """Rates and coverage fire only when worse than the limit."""
    mode = _mode(
        tmp_path, ladder=_ladder(), scoring="records_abstentions = true",
        demotion='min_precision = 0.5\nmax_fp_rate = 0.5\nmin_coverage = 0.5\nmin_labels = 1\nthreshold_basis = "t"',
    )
    # TP 1, FP 1, TN 1: precision 0.5 and FP rate 0.5. Three verdicts and three abstentions: coverage 0.5.
    records = [_v("h", "s:0", True, SINCE), _v("h", "s:1", True, SINCE), _v("h", "s:2", False, SINCE)]
    records += [_l("h", "s:0", True, SINCE), _l("h", "s:1", False, SINCE), _l("h", "s:2", False, SINCE)]
    records += [_a("h", f"a:{i}", SINCE) for i in range(3)]
    result = _run(tmp_path, mode, records)
    m = result.metrics
    assert (m["precision"], m["fp_rate"], m["coverage"]) == (0.5, 0.5, 0.5)
    assert (result.fired, result.exit_code) == ([], 0)


def test_coverage_is_never_a_figure_when_not_recorded(tmp_path: Path) -> None:
    mode = _mode(tmp_path, ladder=_ladder(), scoring='stratum_field = "project"', demotion='restores = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, [_v("h", "s:1", True, SINCE, project="p")])
    assert result.metrics["coverage"] is None
    assert result.metrics["strata"]["p"]["coverage"] is None


def test_labels_from_a_source_that_is_not_allowed_do_not_count(tmp_path: Path) -> None:
    mode = _mode(tmp_path, ladder=_ladder(), demotion='min_precision = 0.5\nmin_labels = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, [_v("h", "s:1", True, SINCE), _l("h", "s:1", False, SINCE, source="retrospective")])
    assert result.metrics["labels_new"] == 0
    assert "precision: 0/1 labels" in result.not_evaluated


def test_abstentions_alone_are_records(tmp_path: Path) -> None:
    mode = _mode(tmp_path, ladder=_ladder(), demotion='restores = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, [_a("h", "s:1", SINCE)])
    assert (result.exit_code, result.reason) == (0, None)


def test_blank_threshold_basis_is_a_config_error(tmp_path: Path) -> None:
    mode = _mode(tmp_path, ladder=_ladder(), demotion='restores = 1\nthreshold_basis = " "')
    assert _run(tmp_path, mode, []).exit_code == 3


def test_health_exits_3_when_the_file_does_not_load(tmp_path: Path) -> None:
    mode = _mode(tmp_path, ladder=_ladder(), demotion='restores = 0\nthreshold_basis = "t"')
    (tmp_path / "logs").mkdir()
    with pytest.raises(SystemExit) as exit_info:
        app(["shadow", "health", str(mode), "--records-dir", str(tmp_path / "logs")])
    assert exit_info.value.code == 3


def test_a_new_version_that_only_abstains_is_unproven(tmp_path: Path) -> None:
    mode = _mode(
        tmp_path, ladder=_ladder(proven="4"), scoring="records_abstentions = true",
        promotion='feature_version = "4"', demotion='min_coverage = 0.5\nthreshold_basis = "t"',
    )
    records = [_v("h", "s:1", True, SINCE, version="4")] + [_a("h", f"a:{i}", SINCE + 1, version="5") for i in range(3)]
    result = _run(tmp_path, mode, records)
    assert (result.exit_code, result.fired) == (1, ["unproven_version:5/proven:4"])


def test_newest_version_tie_goes_to_the_later_line(tmp_path: Path) -> None:
    mode = _mode(tmp_path, ladder=_ladder(proven="4"), demotion='restores = 1\nthreshold_basis = "t"')
    result = _run(tmp_path, mode, [_v("h", "s:1", True, SINCE, version="4"), _v("h", "s:2", True, SINCE, version="5")])
    assert result.fired == ["unproven_version:5/proven:4"]


def test_strata_show_abstentions_coverage_and_intervals(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """D3: a stratum that only abstains is shown, and no stratum changes the exit code."""
    mode = _mode(
        tmp_path, ladder=_ladder(), scoring='records_abstentions = true\nstratum_field = "project"',
        demotion='restores = 1\nthreshold_basis = "t"',
    )
    records = [_v("h", "s:1", True, SINCE, project="p1"), _l("h", "s:1", False, SINCE), _a("h", "s:2", SINCE, project="p1")]
    records += [_a("h", f"w:{i}", SINCE, project="weak") for i in range(5)]
    result = _run(tmp_path, mode, records)
    p1, weak = result.metrics["strata"]["p1"], result.metrics["strata"]["weak"]
    assert (p1["verdicts"], p1["abstentions"], p1["coverage"], p1["fp"], p1["fp_rate"]) == (1, 1, 0.5, 1, 1.0)
    assert p1["precision_ci"] == result.metrics["precision_ci"] and p1["fp_rate_ci"] == result.metrics["fp_rate_ci"]
    assert (weak["verdicts"], weak["abstentions"], weak["coverage"], weak["precision_ci"]) == (0, 5, 0.0, None)
    assert result.exit_code == 0
    with pytest.raises(SystemExit):
        app(["shadow", "health", str(mode), "--records-dir", str(tmp_path / "logs")])
    assert "weak: verdicts 0, abstentions 5" in capsys.readouterr().out


@pytest.mark.parametrize(("feature", "subject"), [("h", ""), ("h", "  "), ("", "s:1")])
def test_override_refuses_blank_names(tmp_path: Path, feature: str, subject: str) -> None:
    """A blank key would be written but never counted."""
    assert not write_override_record(
        feature, subject, kind="restore", reason="r", actor="owner", records_dir=tmp_path / "logs"
    )
    assert not (tmp_path / "logs").exists()


def test_override_is_not_reported_written_unless_it_is_on_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cisternal.shadow.events._override_on_disk", lambda *_: False)
    assert not write_override_record("h", "s:1", kind="restore", reason="r", actor="owner", records_dir=tmp_path)
