"""JAX-free, stdlib-only probe-record core and claim-validity contract."""

from __future__ import annotations

from cisternal_core.probe.claims import (
    CONTRACT_VERSION,
    PROBE_CONTRACT_VERSION,
    REQUIRED_METRICS,
    SCALE_EXTRAPOLATION_LIMIT,
    ClaimClass,
    ClaimValidityError,
    assert_claim_supported,
    paired_configs,
    permitted_claims,
    probe_contract_version,
    select_sources,
)
from cisternal_core.probe.record import (
    PROBE_RECORD_JSON_SCHEMA,
    ProbeRecord,
    capture_device_kind,
    capture_git_sha,
    capture_jax_version,
    capture_jaxlib_version,
    capture_timestamp,
    capture_x64_enabled,
    capture_xla_flags,
    normalize_device_kind,
    probe_record_json_schema,
)

__all__ = [
    "CONTRACT_VERSION",
    "PROBE_CONTRACT_VERSION",
    "PROBE_RECORD_JSON_SCHEMA",
    "REQUIRED_METRICS",
    "SCALE_EXTRAPOLATION_LIMIT",
    "ClaimClass",
    "ClaimValidityError",
    "ProbeRecord",
    "assert_claim_supported",
    "capture_device_kind",
    "capture_git_sha",
    "capture_jax_version",
    "capture_jaxlib_version",
    "capture_timestamp",
    "capture_x64_enabled",
    "capture_xla_flags",
    "normalize_device_kind",
    "paired_configs",
    "permitted_claims",
    "probe_contract_version",
    "probe_record_json_schema",
    "select_sources",
]
