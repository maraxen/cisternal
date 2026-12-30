"""Shadow health: should a promoted feature go back down? (spec 261230 §4.2 and §4.4).

Read-only. `shadow health` applies the [demotion] limits of a mode file to the records made
since the feature's stage was last set (`[ladder] stage_since`). It reports which rules fired
and which could not be evaluated. A person commits any stage change (spec D2); nothing here
writes a mode file.

Two layers, so the pure part can be tested without files:
- `evaluate_health(mode_data, collected)`: pure. Config checks, window counts, rules, exit code.
- `health_mode_state(path, ...)`: resolves paths, loads the mode file, scans the records.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cisternal.shadow.mode_state import (
    DEFAULT_ALLOWED_LABEL_SOURCES,
    DEMOTION_LIMIT_KEYS,
    DEMOTION_RATE_KEYS,
    VALID_STAGES,
    load_mode_state,
    records_for,
    toml_path_for,
)
from cisternal.shadow.resolution import find_repo_root
from cisternal.shadow.ruling.adapters import parse_ruled_at
from cisternal.shadow.scoring import (
    Collected,
    collect_records,
    compute_wilson_interval,
    confusion,
    coverage_of,
    gather_files,
    summarize,
)

ACTIVE_STAGES: tuple[str, ...] = ("advisory", "enforce")
_STAGE_INDEX: dict[str, int] = {stage: i for i, stage in enumerate(VALID_STAGES)}


def since_epoch(raw: Any) -> float | None:
    """`stage_since` as epoch seconds. None when it is not a date and time with a zone."""
    if isinstance(raw, dt.datetime):
        if raw.tzinfo is None:
            return None
        return raw.timestamp()
    if isinstance(raw, str):
        try:
            parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return parsed.timestamp()
    return None


@dataclass(frozen=True)
class HealthWindow:
    """What the scan needs from the mode file: the window start, the proven version, and more."""

    since: float | None
    proven_version: str | None
    stratum_field: str | None
    allowed_label_sources: frozenset[str]


def health_window(mode_data: dict[str, Any]) -> HealthWindow:
    """The scan settings for a mode file. An unreadable stage_since gives no window here."""
    ladder = mode_data.get("ladder", {})
    promo = mode_data.get("promotion", {})
    scoring = mode_data.get("scoring", {})
    since = since_epoch(ladder["stage_since"]) if "stage_since" in ladder else None
    proven = ladder.get("proven_version")
    if proven is None:
        proven = promo.get("feature_version")
    allowed = frozenset(promo.get("allowed_label_sources", DEFAULT_ALLOWED_LABEL_SOURCES))
    return HealthWindow(
        since=since,
        proven_version=proven,
        stratum_field=scoring.get("stratum_field"),
        allowed_label_sources=allowed,
    )


def collect_health(
    mode_data: dict[str, Any],
    files: list[Path],
    *,
    labels_file: Path | str | None = None,
) -> Collected:
    """The one shared scan, with health's window, proven-version filter and stratum field."""
    window = health_window(mode_data)
    return collect_records(
        str(mode_data["feature"]["name"]),
        files,
        labels_file=labels_file,
        allowed_label_sources=set(window.allowed_label_sources),
        feature_version=window.proven_version,
        since=window.since,
        stratum_field=window.stratum_field,
    )


def config_errors(mode_data: dict[str, Any]) -> list[str]:
    """Checks that apply at advisory or enforce only (spec 4.2). Empty when the settings are fine."""
    errors: list[str] = []
    ladder = mode_data.get("ladder", {})
    promo = mode_data.get("promotion", {})
    stage = str(ladder.get("current_stage", "off"))
    if "stage_since" in ladder and since_epoch(ladder["stage_since"]) is None:
        errors.append("[ladder] stage_since must be a date and time with a timezone")

    dem = mode_data.get("demotion")
    if dem is None:
        return errors
    if "stage_since" not in ladder:
        errors.append("[demotion] needs [ladder] stage_since")
    basis = dem.get("threshold_basis")
    if basis is None or not str(basis).strip():
        errors.append("[demotion] needs a non-empty threshold_basis")
    if not any(key in dem for key in DEMOTION_LIMIT_KEYS):
        errors.append("[demotion] needs at least one limit")
    if promo.get("feature_version") is not None and ladder.get("proven_version") is None:
        errors.append("[demotion] needs [ladder] proven_version when [promotion] feature_version is set")
    if any(key in dem for key in DEMOTION_RATE_KEYS):
        min_labels = dem.get("min_labels")
        if not isinstance(min_labels, int) or isinstance(min_labels, bool) or min_labels < 1:
            errors.append("[demotion] a rate limit needs min_labels of 1 or more")
    fallback = str(dem.get("fallback_stage", "shadow"))
    if stage in _STAGE_INDEX and _STAGE_INDEX[fallback] >= _STAGE_INDEX[stage]:
        errors.append(f"[demotion] fallback_stage ({fallback}) must be below current_stage ({stage})")

    # Demotion limits may not be stricter than the promotion limits they mirror (spec 4.2).
    stricter = {
        "min_precision": lambda d, p: d > p,
        "max_fp_rate": lambda d, p: d < p,
        "min_coverage": lambda d, p: d > p,
    }
    for key, is_stricter in stricter.items():
        if key in dem and key in promo and is_stricter(dem[key], promo[key]):
            errors.append(f"[demotion] {key} is stricter than [promotion] {key}")
    return errors


def _rate(value: float | None) -> float | None:
    return round(value, 4) if value is not None else None


def _interval(hits: int, total: int, confidence: float) -> list[float] | None:
    """Wilson interval for display; None when there is nothing to divide by."""
    if total == 0:
        return None
    low, high = compute_wilson_interval(hits, total, confidence)[:2]
    return [round(low, 4), round(high, 4)]


@dataclass(frozen=True)
class HealthResult:
    """The `shadow health` report. exit_code follows the table in spec 4.4."""

    feature: str
    current_stage: str
    exit_code: int
    reason: str | None
    config_errors: list[str]
    fired: list[str]
    not_evaluated: list[str]
    metrics: dict[str, Any] = field(default_factory=dict)
    # Human-readable log_dir resolution provenance (CLI stderr only; not in to_dict).
    log_dir_provenance: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature": self.feature,
            "current_stage": self.current_stage,
            "exit_code": self.exit_code,
            "reason": self.reason,
            "config_errors": self.config_errors,
            "fired": self.fired,
            "not_evaluated": self.not_evaluated,
            "metrics": self.metrics,
        }


def evaluate_health(
    mode_data: dict[str, Any],
    coll: Collected,
    *,
    confidence: float = 0.95,
) -> HealthResult:
    """Apply the demotion rules to one scan. Pure: no files, no clock."""
    feature = str(mode_data["feature"]["name"])
    ladder = mode_data.get("ladder", {})
    stage = str(ladder.get("current_stage", "off"))
    if stage not in ACTIVE_STAGES:
        return HealthResult(feature, stage, 2, "not_promoted", [], [], [])

    errors = config_errors(mode_data)
    if errors:
        return HealthResult(feature, stage, 3, "config", errors, [], [])

    window = health_window(mode_data)
    since = window.since
    dem: dict[str, Any] | None = mode_data.get("demotion")
    positive = mode_data.get("scoring", {}).get("positive_label", True)
    records_abstentions = mode_data.get("scoring", {}).get("records_abstentions") is True

    def in_window(ts: float) -> bool:
        return since is None or ts >= since

    # Verdicts and abstentions were cut to the window and proven version by the scan.
    verdicts = coll.verdicts
    abstained = coll.abstained
    seen_overrides = {(sk, kind) for ts, kind, sk in coll.overrides if in_window(ts)}
    restores_n = sum(1 for _, kind in seen_overrides if kind == "restore")
    overrides_n = sum(1 for _, kind in seen_overrides if kind == "override")

    def label_time(sk: str) -> float:
        record_time = coll.labels[sk][1]
        instant = parse_ruled_at(coll.label_ruled_at.get(sk))
        if instant == parse_ruled_at(None):
            return record_time
        return instant.timestamp()

    # A label counts only when the label chosen by today's rules was itself made in the window (AC6).
    new_labels = {sk: lbl for sk, lbl in coll.labels.items() if since is None or label_time(sk) >= since}
    conf = confusion(verdicts, new_labels, positive)
    s = summarize(conf, confidence)
    coverage = coverage_of(len(verdicts), len(abstained)) if records_abstentions else None
    counted = len(verdicts) + len(abstained) + overrides_n + restores_n

    fired: list[str] = []
    not_evaluated: list[str] = []

    # Version rule: the newest verdict or abstention, of any version and time, must come from the
    # proven version. Abstentions count, so a new version that only abstains is noticed.
    proven = window.proven_version
    if proven is None:
        not_evaluated.append("unproven_version: not evaluated (no proven version)")
    elif coll.newest_decision is None:
        not_evaluated.append("unproven_version: not evaluated (no verdicts or abstentions)")
    elif coll.newest_decision[1] != proven:
        fired.append(f"unproven_version:{coll.newest_decision[1]}/proven:{proven}")

    if dem is not None:
        if "restores" in dem and restores_n >= dem["restores"]:
            fired.append(f"restores:{restores_n}/{dem['restores']}")
        if "overrides" in dem and overrides_n >= dem["overrides"]:
            fired.append(f"overrides:{overrides_n}/{dem['overrides']}")

        # A rate limit always has min_labels here: config_errors refuses it otherwise.
        min_labels = int(dem.get("min_labels") or 0)
        if "min_precision" in dem:
            den = s.tp + s.fp  # predicted positives
            if den < min_labels:
                not_evaluated.append(f"precision: {den}/{min_labels} labels")
            elif s.precision is not None and s.precision < dem["min_precision"]:
                fired.append(f"precision:{s.precision:.2f}/{dem['min_precision']:.2f}")
        if "max_fp_rate" in dem:
            den = s.fp + s.tn  # labelled negatives
            if den < min_labels:
                not_evaluated.append(f"fp_rate: {den}/{min_labels} labels")
            elif s.fp_rate is not None and s.fp_rate > dem["max_fp_rate"]:
                fired.append(f"fp_rate:{s.fp_rate:.2f}/{dem['max_fp_rate']:.2f}")
        if "min_coverage" in dem:
            if not records_abstentions:
                not_evaluated.append("coverage: not recorded")
            elif coverage is None:
                not_evaluated.append("coverage: no subjects")
            elif coverage < dem["min_coverage"]:
                fired.append(f"coverage:{coverage:.2f}/{dem['min_coverage']:.2f}")

    if fired:
        exit_code, reason = 1, None
    elif dem is None:
        exit_code, reason = 2, "no_demotion_rules"
    elif counted == 0:
        exit_code, reason = 2, "no_records"
    else:
        exit_code, reason = 0, None

    strata: dict[str, dict[str, Any]] = {}
    if window.stratum_field is not None:
        # Abstained subjects count too: a stratum that only abstains is the one to show.
        for value in sorted({coll.strata.get(sk, "(none)") for sk in (*verdicts, *abstained)}):
            sub_v = {sk: v for sk, v in verdicts.items() if coll.strata.get(sk, "(none)") == value}
            sub_l = {sk: v for sk, v in new_labels.items() if coll.strata.get(sk, "(none)") == value}
            sub_a = sum(1 for sk in abstained if coll.strata.get(sk, "(none)") == value)
            sc = confusion(sub_v, sub_l, positive)
            ss = summarize(sc, confidence)
            strata[value] = {
                "verdicts": len(sub_v), "abstentions": sub_a,
                "tp": sc.tp, "fp": sc.fp, "tn": sc.tn, "fn": sc.fn,
                "precision": _rate(ss.precision),
                "precision_ci": _interval(sc.tp, sc.tp + sc.fp, confidence),
                "fp_rate": _rate(ss.fp_rate),
                "fp_rate_ci": _interval(sc.fp, sc.fp + sc.tn, confidence),
                "coverage": _rate(coverage_of(len(sub_v), sub_a)) if records_abstentions else None,
            }

    metrics: dict[str, Any] = {
        "window_since": str(ladder["stage_since"]) if since is not None else None,
        "proven_version": proven,
        "counted": counted,
        "verdicts": len(verdicts),
        "abstentions": len(abstained),
        "overrides": overrides_n,
        "restores": restores_n,
        "labels_new": len(set(verdicts) & set(new_labels)),
        "tp": s.tp,
        "fp": s.fp,
        "tn": s.tn,
        "fn": s.fn,
        "precision": _rate(s.precision),
        "precision_ci": _interval(s.tp, s.tp + s.fp, confidence),
        "fp_rate": _rate(s.fp_rate),
        "fp_rate_ci": _interval(s.fp, s.fp + s.tn, confidence),
        "coverage": _rate(coverage),
        "records_abstentions": records_abstentions,
        "verdicts_by_version": dict(sorted(coll.verdict_versions.items())),
        "overrides_ever_recorded": bool(coll.overrides),
        "strata": strata,
    }
    return HealthResult(feature, stage, exit_code, reason, [], fired, not_evaluated, metrics)


def health_mode_state(
    feature_or_path: str | Path,
    *,
    records_dir: Path | None = None,
    verdicts_file: Path | None = None,
    labels_file: Path | None = None,
    mode_state_dir: Path | None = None,
    repo_root: Path | None = None,
    confidence: float = 0.95,
) -> HealthResult:
    """Resolve paths, load the mode file, scan the records and evaluate health (read-only)."""
    root = repo_root or find_repo_root()
    toml_path = toml_path_for(feature_or_path, root=root, mode_state_dir=mode_state_dir)
    mode_data = load_mode_state(toml_path)
    effective_records_dir, provenance = records_for(
        records_dir, verdicts_file=verdicts_file, labels_file=labels_file, root=root
    )
    files = gather_files(effective_records_dir, verdicts_file=verdicts_file, labels_file=labels_file)
    coll = collect_health(mode_data, files, labels_file=labels_file)
    result = evaluate_health(mode_data, coll, confidence=confidence)
    return dataclasses.replace(result, log_dir_provenance=provenance)
