"""Shadow telemetry events emission (spec §3.1).

Provides non-blocking emit functions for:
- shadow.verdict: candidate feature outputs
- shadow.label: ground-truth labels with provenance
- shadow.isolation: actor isolation audit verification results
"""

from __future__ import annotations

import dataclasses
import json
import logging
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from cisternal.shadow.scoring import gather_files
from cisternal.telemetry.context import _build_record
from cisternal.telemetry.pipeline import (
    _normalize_level,
    get_pipeline,
    init_pipeline,
    shutdown_pipeline,
)


def _emit_shadow_record(name: str, level: int | str | None, fields: dict[str, Any]) -> bool:
    """Emit a shadow record through the telemetry pipeline.

    Returns:
        True means the record was enqueued, not written. False if the
        pipeline is uninitialized, shut down, full, or the event is below
        min_level. Never raises.
    """
    try:
        pipeline = get_pipeline()
        if pipeline is None:
            return False

        severity = _normalize_level(level)
        if severity is None:
            severity = logging.INFO

        min_level = getattr(pipeline, "min_level", None)
        if min_level is not None and severity < min_level:
            return False

        record = _build_record(name, ts=time.time(), **fields)
        if record is None:
            return False

        if severity != record.severity:
            record = dataclasses.replace(record, severity=severity)

        old_emitted = pipeline.events_emitted
        pipeline.emit(record)
        return pipeline.events_emitted > old_emitted
    except Exception as exc:
        print(f"[cisternal] emit shadow record ({name!r}) failed: {exc}", file=sys.stderr)
        return False


def emit_verdict(
    feature: str,
    subject_key: str,
    verdict: dict[str, Any] | bool | str | int,
    *,
    stage: str = "shadow",
    feature_version: str = "0.1.0",
    inputs_sha256: str = "",
    level: int | str | None = None,
    **extra_fields: Any,
) -> bool:
    """Emit a shadow.verdict event for a feature evaluation.

    Args:
        feature: Unique feature identifier slug.
        subject_key: Item correlation key (<entity_type>:<id>).
        verdict: Candidate output payload (dict, bool, str, or int).
        stage: Current lifecycle ladder stage (off, shadow, advisory, enforce).
        feature_version: Version identifier or content hash of candidate logic.
        inputs_sha256: SHA-256 hash of the exact input payload fed to the feature.
        level: Optional log level severity override.
        **extra_fields: Additional domain metadata attached to payload fields.

    Returns:
        True means the record was enqueued, not written. False otherwise.
        Never raises.
    """
    fields: dict[str, Any] = {
        "feature": feature,
        "subject_key": subject_key,
        "verdict": verdict,
        "stage": stage,
        "feature_version": feature_version,
        "inputs_sha256": inputs_sha256,
        **extra_fields,
    }
    return _emit_shadow_record("shadow.verdict", level, fields)


def emit_label(
    feature: str,
    subject_key: str,
    label: Any,
    *,
    label_source: str = "at_work",
    labeller: str = "agent",
    level: int | str | None = None,
    **extra_fields: Any,
) -> bool:
    """Emit a shadow.label event attaching ground truth to a subject_key.

    Args:
        feature: Unique feature identifier slug matching the verdict.
        subject_key: Item correlation key matching the verdict.
        label: Ground truth label value.
        label_source: Provenance category (at_work, owner_confirmed, retrospective, frozen_gold).
        labeller: Identifier of agent or user who authored the label.
        level: Optional log level severity override.
        **extra_fields: Additional domain metadata attached to payload fields.

    Returns:
        True means the record was enqueued, not written. False otherwise.
        Never raises.
    """
    fields: dict[str, Any] = {
        "feature": feature,
        "subject_key": subject_key,
        "label": label,
        "label_source": label_source,
        "labeller": labeller,
        **extra_fields,
    }
    return _emit_shadow_record("shadow.label", level, fields)


OVERRIDE_KINDS: tuple[str, ...] = ("override", "restore")


def emit_abstain(
    feature: str,
    subject_key: str,
    *,
    reasons: list[str],
    stage: str,
    feature_version: str,
    **extra_fields: Any,
) -> bool:
    """Emit a shadow.abstain event: the feature looked at this subject and gave no verdict.

    Args:
        feature: Unique feature identifier slug.
        subject_key: Item correlation key (<entity_type>:<id>).
        reasons: Why no verdict was given.
        stage: Current lifecycle ladder stage (off, shadow, advisory, enforce).
        feature_version: Version of the feature that abstained.
        **extra_fields: Additional domain metadata attached to payload fields.

    Returns:
        True means the record was enqueued, not written. False otherwise.
        Never raises.
    """
    fields: dict[str, Any] = {
        "feature": feature,
        "subject_key": subject_key,
        "reasons": reasons,
        "stage": stage,
        "feature_version": feature_version,
        **extra_fields,
    }
    return _emit_shadow_record("shadow.abstain", None, fields)


def emit_override(
    feature: str,
    subject_key: str,
    *,
    kind: str,
    reason: str,
    actor: str,
    feature_version: str | None = None,
    **extra_fields: Any,
) -> bool:
    """Emit a shadow.override event: a person rejected an outcome, or an action was undone.

    Args:
        feature: Unique feature identifier slug.
        subject_key: Item correlation key the override applies to.
        kind: "override" (a person rejected the outcome) or "restore" (an applied action was undone).
        reason: Free-text reason for the override.
        actor: Who made the decision.
        feature_version: Version the override was made under, if known.
        **extra_fields: Additional domain metadata attached to payload fields.

    Returns:
        True means the record was enqueued, not written. False for an unknown kind, or
        when the pipeline did not accept it. Never raises.
    """
    if kind not in OVERRIDE_KINDS:
        print(
            f"[cisternal] emit shadow record ('shadow.override') failed: "
            f"kind must be one of {list(OVERRIDE_KINDS)}, got {kind!r}",
            file=sys.stderr,
        )
        return False
    fields: dict[str, Any] = {
        "feature": feature,
        "subject_key": subject_key,
        "kind": kind,
        "reason": reason,
        "actor": actor,
        "feature_version": feature_version,
        **extra_fields,
    }
    return _emit_shadow_record("shadow.override", None, fields)


def emit_isolation(
    feature: str,
    writes_isolated: bool,
    leaked_paths: list[str],
    enforced_by: str,
    *,
    level: int | str | None = None,
    **extra_fields: Any,
) -> bool:
    """Emit a shadow.isolation audit event recording actor side-effect confinement.

    Args:
        feature: Unique feature identifier slug.
        writes_isolated: True if live output was identical and no writes leaked.
        leaked_paths: List of file paths written or modified outside allowed dirs.
        enforced_by: Enforcer test symbol (<relative_path>::<symbol_name>).
        level: Optional log level severity override.
        **extra_fields: Additional domain metadata attached to payload fields.

    Returns:
        True means the record was enqueued, not written. False otherwise.
        Never raises.
    """
    fields: dict[str, Any] = {
        "feature": feature,
        "writes_isolated": writes_isolated,
        "leaked_paths": leaked_paths,
        "enforced_by": enforced_by,
        **extra_fields,
    }
    return _emit_shadow_record("shadow.isolation", level, fields)


def write_override_record(
    feature: str,
    subject_key: str,
    *,
    kind: str,
    reason: str,
    actor: str,
    records_dir: Path,
    feature_version: str | None = None,
) -> bool:
    """Write one shadow.override record into records_dir, then read it back.

    Used by `cisternal shadow override`, which is a one-shot process: it starts its own
    pipeline on records_dir, flushes it, and looks for the record it wrote. True only when
    the record is on disk. Never raises.
    """
    if not feature.strip() or not subject_key.strip():
        # The record scan skips blank keys, so this record would never be counted.
        print("[cisternal] write shadow.override failed: feature and subject_key must not be blank", file=sys.stderr)
        return False
    override_id = uuid.uuid4().hex
    try:
        init_pipeline(log_dir=Path(records_dir))
        try:
            queued = emit_override(
                feature,
                subject_key,
                kind=kind,
                reason=reason,
                actor=actor,
                feature_version=feature_version,
                override_id=override_id,
            )
        finally:
            shutdown_pipeline()
    except Exception as exc:
        print(f"[cisternal] write shadow.override failed: {exc}", file=sys.stderr)
        return False
    return queued and _override_on_disk(Path(records_dir), override_id)


def _override_on_disk(records_dir: Path, override_id: str) -> bool:
    """True when a shadow.override record with this id is in a telemetry file of records_dir."""
    for path in gather_files(records_dir):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if override_id not in line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict) or record.get("name") != "shadow.override":
                continue
            fields = record.get("fields") if isinstance(record.get("fields"), dict) else record
            if fields.get("override_id") == override_id:
                return True
    return False
