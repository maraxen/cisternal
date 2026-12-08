"""Tests for cisternal_core.probe: ProbeRecord + claim-validity contract."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from cisternal_core.probe.claims import (
    CONTRACT_VERSION,
    PROBE_CONTRACT_VERSION,
    ClaimClass,
    ClaimValidityError,
    assert_claim_supported,
    paired_configs,
    probe_contract_version,
    select_sources,
)
from cisternal_core.probe.record import ProbeRecord, _normalize_device_kind


def _record(
    *,
    stage: int,
    platform: str = "gpu",
    device_kind: str | None = "h200",
    n_atoms: int = 5000,
    metrics: dict[str, float | int | str] | None = None,
    scopes: dict[str, tuple[float, int] | None] | None = None,
    attribution_method: dict[str, str] | None = None,
    config: dict[str, str] | None = None,
    xla_flags: str = "",
    probe_id: str = "test-probe",
    git_sha: str = "cafefeed",
) -> ProbeRecord:
    return ProbeRecord(
        probe_id=probe_id,
        stage=stage,
        n_atoms=n_atoms,
        platform=platform,
        device_kind=device_kind,
        metrics=dict(metrics or {}),
        scopes=scopes,
        attribution_method=attribution_method,
        config=dict(config or {}),
        xla_flags=xla_flags,
        git_sha=git_sha,
    )


def _term_ranking_record(stage: int, **overrides: Any) -> ProbeRecord:
    defaults: dict[str, Any] = dict(
        metrics={"total_step_seconds": 1.0},
        scopes={"bonded": (0.1, 10), "pme_recip": (0.2, 5)},
        attribution_method={"bonded": "named_scope", "pme_recip": "named_scope"},
    )
    defaults.update(overrides)
    return _record(stage=stage, **defaults)


def _end_to_end_record(n_atoms: int, **overrides: Any) -> ProbeRecord:
    defaults: dict[str, Any] = dict(metrics={"total_step_seconds": 1.0})
    defaults.update(overrides)
    return _record(stage=2, n_atoms=n_atoms, **defaults)


def test_contract_version_aliases_equal_3_0() -> None:
    assert CONTRACT_VERSION == "3.0"
    assert PROBE_CONTRACT_VERSION == "3.0"
    assert probe_contract_version == "3.0"
    rec = _record(stage=0)
    assert rec.contract_version == "3.0"
    assert rec.probe_contract_version == "3.0"


def test_stage2_gpu_platform_mismatch_raises_at_construction() -> None:
    with pytest.raises(ClaimValidityError):
        _record(stage=2, platform="cpu")


def test_stage2_requires_device_kind() -> None:
    with pytest.raises(ClaimValidityError):
        _record(stage=2, device_kind=None)


def test_invalid_stage_raises() -> None:
    with pytest.raises(ClaimValidityError):
        _record(stage=4)


def test_non_positive_n_atoms_raises() -> None:
    with pytest.raises(ClaimValidityError):
        _record(stage=0, n_atoms=0)


def test_json_round_trip_preserves_scopes_tuple_vs_none() -> None:
    rec = _term_ranking_record(stage=2, scopes={"bonded": (0.1, 10), "pme_recip": None})
    restored = ProbeRecord.from_json(rec.to_json())
    assert restored.scopes is not None
    assert restored.scopes["bonded"] == (0.1, 10)
    assert isinstance(restored.scopes["bonded"], tuple)
    assert restored.scopes["pme_recip"] is None


def test_stage1_record_raises_on_term_ranking() -> None:
    records = [_term_ranking_record(stage=1)]
    with pytest.raises(ClaimValidityError):
        assert_claim_supported(records, ClaimClass.TERM_RANKING)


def test_stage2_record_permits_term_ranking() -> None:
    records = [_term_ranking_record(stage=2)]
    assert_claim_supported(records, ClaimClass.TERM_RANKING)


def test_mixed_stage_set_selects_stage2_and_permits_term_ranking() -> None:
    records = [
        _term_ranking_record(stage=0, platform="cpu", device_kind=None),
        _term_ranking_record(stage=1, platform="cpu", device_kind=None),
        _term_ranking_record(stage=2),
    ]
    assert_claim_supported(records, ClaimClass.TERM_RANKING)
    with pytest.raises(ClaimValidityError):
        assert_claim_supported(records[:2], ClaimClass.TERM_RANKING)


def test_scopes_none_raises_on_term_ranking_even_at_stage2() -> None:
    records = [_term_ranking_record(stage=2, scopes=None)]
    with pytest.raises(ClaimValidityError):
        assert_claim_supported(records, ClaimClass.TERM_RANKING)


def test_differing_xla_flags_raises_on_term_ranking() -> None:
    records = [
        _term_ranking_record(stage=2, xla_flags="", probe_id="a"),
        _term_ranking_record(stage=2, xla_flags="--xla_gpu_shard_autotuning=false", probe_id="b"),
    ]
    with pytest.raises(ClaimValidityError):
        assert_claim_supported(records, ClaimClass.TERM_RANKING)


def test_differing_device_kind_raises_on_term_ranking() -> None:
    records = [
        _term_ranking_record(stage=2, device_kind="h200", probe_id="a"),
        _term_ranking_record(stage=2, device_kind="l40s", probe_id="b"),
    ]
    with pytest.raises(ClaimValidityError):
        assert_claim_supported(records, ClaimClass.TERM_RANKING)


def test_end_to_end_without_target_and_without_allow_no_target_raises() -> None:
    records = [_end_to_end_record(n_atoms=5000)]
    with pytest.raises(ClaimValidityError):
        assert_claim_supported(records, ClaimClass.END_TO_END)


def test_end_to_end_allow_no_target_does_not_raise() -> None:
    records = [_end_to_end_record(n_atoms=5000)]
    assert_claim_supported(records, ClaimClass.END_TO_END, allow_no_target=True)


def test_stage2_n_atoms_2000_raises_end_to_end_against_20k_target() -> None:
    records = [_end_to_end_record(n_atoms=2000)]
    with pytest.raises(ClaimValidityError):
        assert_claim_supported(records, ClaimClass.END_TO_END, target_n_atoms=23558)


def test_end_to_end_min_reducer_flips_passing_claim_to_raising() -> None:
    target = 20000
    passing = [_end_to_end_record(n_atoms=5000)]
    assert_claim_supported(passing, ClaimClass.END_TO_END, target_n_atoms=target)
    tightened = passing + [_end_to_end_record(n_atoms=1000, probe_id="smaller")]
    with pytest.raises(ClaimValidityError):
        assert_claim_supported(tightened, ClaimClass.END_TO_END, target_n_atoms=target)


def test_select_sources_metric_vs_scope_empty_result_messages_differ() -> None:
    with pytest.raises(ClaimValidityError, match="required metrics"):
        select_sources([_record(stage=2, metrics={})], ClaimClass.TERM_RANKING)

    has_metric_no_scopes = _record(stage=2, metrics={"total_step_seconds": 1.0}, scopes=None)
    with pytest.raises(ClaimValidityError, match="attributed scopes"):
        select_sources([has_metric_no_scopes], ClaimClass.TERM_RANKING)


def test_device_kind_defaults_none_on_cpu_only_stage() -> None:
    rec = ProbeRecord(probe_id="p", stage=0, n_atoms=100, platform="cpu")
    assert rec.device_kind is None
    assert rec.jax_version == "none"
    assert rec.jaxlib_version == "none"
    assert rec.x64_enabled is False


def test_metrics_coercion_and_nonfinite_rejection() -> None:
    rec = _record(stage=0, metrics={"x": "1.5"})
    assert rec.metrics["x"] == 1.5 and isinstance(rec.metrics["x"], float)
    bad_vals: tuple[Any, ...] = ("not-a-number", float("nan"), float("inf"), True)
    for bad in bad_vals:
        with pytest.raises(ClaimValidityError):
            _record(stage=0, metrics={"x": bad})


def test_git_sha_unanimity_and_unverifiable_rejection() -> None:
    with pytest.raises(ClaimValidityError):
        assert_claim_supported(
            [
                _term_ranking_record(stage=2, git_sha="aaaa111", probe_id="a"),
                _term_ranking_record(stage=2, git_sha="bbbb222", probe_id="b"),
            ],
            ClaimClass.TERM_RANKING,
        )
    for bad_sha in ("unknown", "aaaa111-dirty", "aaaa111-unverified", ""):
        with pytest.raises(ClaimValidityError):
            assert_claim_supported(
                [_term_ranking_record(stage=2, git_sha=bad_sha)], ClaimClass.TERM_RANKING
            )


def test_from_json_rules_and_backwards_compat() -> None:
    rec = _record(stage=0)
    raw = json.loads(rec.to_json())
    # Unknown field rejected
    with pytest.raises(ClaimValidityError):
        ProbeRecord.from_json(json.dumps({**raw, "some_future_field": "v"}))
    # Missing default_factory field rejected
    del_raw = dict(raw)
    del del_raw["jaxlib_version"]
    with pytest.raises(ClaimValidityError):
        ProbeRecord.from_json(json.dumps(del_raw))
    # Major version mismatch diagnosed even with missing field
    del_raw["contract_version"] = "999.0"
    with pytest.raises(ClaimValidityError, match="major version"):
        ProbeRecord.from_json(json.dumps(del_raw))
    # Accepts probe_contract_version alias in JSON
    alias_raw = dict(raw)
    alias_raw["probe_contract_version"] = alias_raw.pop("contract_version")
    restored = ProbeRecord.from_json(json.dumps(alias_raw))
    assert restored.contract_version == "3.0"
    assert restored.probe_contract_version == "3.0"
    # Rejects conflicting contract_version and probe_contract_version
    with pytest.raises(ClaimValidityError, match="disagree"):
        ProbeRecord.from_json(json.dumps({**raw, "probe_contract_version": "2.0"}))


def test_probe_record_is_frozen() -> None:
    rec = _record(stage=0)
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(rec, "stage", 2)


def test_normalize_device_kind() -> None:
    assert _normalize_device_kind("NVIDIA H200") == "h200"
    assert _normalize_device_kind("NVIDIA RTX PRO 6000 Blackwell") == "rtx_pro_6000_blackwell"
    assert _normalize_device_kind("NVIDIA H200") != _normalize_device_kind("NVIDIA GH200 480GB")


def test_paired_configs() -> None:
    records = [
        _end_to_end_record(
            n_atoms=5000, config={"grid_spacing": "0.1", "mode": "dense"}, probe_id="a"
        ),
        _end_to_end_record(
            n_atoms=5000, config={"grid_spacing": "0.1", "mode": "flash"}, probe_id="b"
        ),
    ]
    pairs = paired_configs(
        records, ClaimClass.END_TO_END, axis="mode", hold_fixed=("grid_spacing",)
    )
    assert len(pairs) == 1
    assert {pairs[0][0].probe_id, pairs[0][1].probe_id} == {"a", "b"}
