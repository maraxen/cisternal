"""Comparison-backend protocol (§8.2 contract 7) and optional ``numpy`` / ``stats`` backends."""

from __future__ import annotations

from typing import Any, Dict, Optional

from cisternal_core.compare.protocol import (
    FORBIDDEN_BACKEND_KEYS,
    STRING_DTYPE,
    ArrayPayload,
    ComparisonBackend,
    ComparisonProtocolError,
    MissingOptionalDependencyError,
    StringArray,
    canonical_array_digest,
    canonical_array_digest_from_npy,
    decode_npy_raw,
    decode_string_npz_payload,
    encode_string_npz,
    run_backend_comparison,
    validate_backend_result,
)


def get_numpy_backend() -> Any:
    """Return the default NumPy comparison backend (requires ``cisternal-core[numpy]``)."""
    from cisternal_core.compare.numpy_backend import get_numpy_backend as _get

    return _get()


def get_backend_identity() -> Dict[str, str]:
    """Return comparison-backend identity metadata (requires ``cisternal-core[numpy]``)."""
    from cisternal_core.compare.numpy_backend import get_backend_identity as _get

    return _get()


def compare_bitwise(
    ours: Any,
    ref: Any,
    *,
    allow_all_nonfinite_matching_masks: bool = False,
) -> Dict[str, Any]:
    """Compare raw little-endian C-order bytes (requires ``cisternal-core[numpy]``)."""
    return get_numpy_backend().compare_bitwise(
        ours, ref, allow_all_nonfinite_matching_masks=allow_all_nonfinite_matching_masks
    )


def compare_within_tolerance(
    ours: Any,
    ref: Any,
    *,
    atol: float,
    rtol: float,
    allow_all_nonfinite_matching_masks: bool = False,
) -> Dict[str, Any]:
    """Elementwise ``abs(a - b) <= atol + rtol * abs(b)`` (requires ``cisternal-core[numpy]``)."""
    return get_numpy_backend().compare_within_tolerance(
        ours,
        ref,
        atol=atol,
        rtol=rtol,
        allow_all_nonfinite_matching_masks=allow_all_nonfinite_matching_masks,
    )


def compare_association(
    ours: Any,
    ref: Any,
    *,
    method: str = "spearman",
    alpha: float = 0.05,
    min_n: int = 3,
    threshold: Optional[float] = None,
    ci_method: Optional[str] = None,
    n_bootstrap: int = 2000,
    seed: int = 0,
) -> Dict[str, Any]:
    """Pearson/Spearman/Kendall association with CI (requires ``cisternal-core[numpy]``)."""
    return get_numpy_backend().compare_association(
        ours,
        ref,
        method=method,
        alpha=alpha,
        min_n=min_n,
        threshold=threshold,
        ci_method=ci_method,
        n_bootstrap=n_bootstrap,
        seed=seed,
    )


def compare_ci_within_margin(
    ours: Any,
    ref: Any,
    *,
    delta: float,
    alpha: float = 0.05,
    n_bootstrap: int = 2000,
    seed: int = 0,
) -> Dict[str, Any]:
    """Bootstrap equivalence CI for ``mean(ours) - mean(ref)`` (requires ``cisternal-core[numpy]``)."""
    return get_numpy_backend().compare_ci_within_margin(
        ours, ref, delta=delta, alpha=alpha, n_bootstrap=n_bootstrap, seed=seed
    )


def compare_tost(
    ours: Any,
    ref: Any,
    *,
    delta: float,
    alpha: float = 0.05,
) -> Dict[str, Any]:
    """Welch Two One-Sided Tests (requires ``cisternal-core[stats]``)."""
    from cisternal_core.compare.stats_backend import compare_tost as _tost

    return _tost(ours, ref, delta=delta, alpha=alpha)


__all__ = [
    "ArrayPayload",
    "ComparisonBackend",
    "ComparisonProtocolError",
    "FORBIDDEN_BACKEND_KEYS",
    "MissingOptionalDependencyError",
    "STRING_DTYPE",
    "StringArray",
    "canonical_array_digest",
    "canonical_array_digest_from_npy",
    "compare_association",
    "compare_bitwise",
    "compare_ci_within_margin",
    "compare_tost",
    "compare_within_tolerance",
    "decode_npy_raw",
    "decode_string_npz_payload",
    "encode_string_npz",
    "get_backend_identity",
    "get_numpy_backend",
    "run_backend_comparison",
    "validate_backend_result",
]
