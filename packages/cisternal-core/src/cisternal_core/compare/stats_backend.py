"""SciPy TOST comparison backend (``cisternal-core[stats]``, §3.4 & WP49c).

CRITICAL: ``scipy`` and ``numpy`` are imported lazily inside functions so importing
``cisternal_core`` or using ``pack``/``probe``/``schemas`` succeeds without them.
"""

from __future__ import annotations

import math
from typing import Any, Dict

from cisternal_core.compare.numpy_backend import (
    _is_string_array,
    _reject_stats_unsupported_dtype,
    _require_numpy,
    _validate_alpha,
    _validate_positive_finite,
)
from cisternal_core.compare.protocol import MissingOptionalDependencyError


def _require_scipy_stats() -> Any:
    try:
        import scipy.stats as scipy_stats
    except ImportError as exc:
        raise MissingOptionalDependencyError(
            "scipy is required for TOST distributional equivalence; "
            "install with: pip install 'cisternal-core[stats]'"
        ) from exc
    return scipy_stats


def compare_tost(
    ours: Any,
    ref: Any,
    *,
    delta: float,
    alpha: float = 0.05,
) -> Dict[str, Any]:
    """Run Welch Two One-Sided Tests (TOST) on ``mean(ours) - mean(ref)`` against ``±delta``."""
    scipy_stats = _require_scipy_stats()
    np = _require_numpy()
    delta_f = _validate_positive_finite(delta, "delta")
    alpha_f = _validate_alpha(alpha, upper=0.5)

    if _is_string_array(ours):
        _reject_stats_unsupported_dtype(np, ours, "ours", "tost")
    if _is_string_array(ref):
        _reject_stats_unsupported_dtype(np, ref, "ref", "tost")
    a = np.asarray(ours)
    b = np.asarray(ref)
    _reject_stats_unsupported_dtype(np, a, "ours", "tost")
    _reject_stats_unsupported_dtype(np, b, "ref", "tost")

    a_f = a.astype(np.float64).ravel()
    b_f = b.astype(np.float64).ravel()
    n_a = int(a_f.size)
    n_b = int(b_f.size)

    if n_a < 2 or n_b < 2:
        return {
            "procedure": "tost",
            "mean_diff": None,
            "se": None,
            "df": None,
            "t1": None,
            "t2": None,
            "p1": None,
            "p2": None,
            "p_value": None,
            "ci_low": None,
            "ci_high": None,
            "delta": delta_f,
            "alpha": alpha_f,
            "ci_level": 1.0 - 2.0 * alpha_f,
            "n_ours": n_a,
            "n_ref": n_b,
            "undefined": True,
            "status": "undefined",
            "reason": "TOST requires at least 2 observations per side (got {}, {})".format(n_a, n_b),
        }

    if not (bool(np.all(np.isfinite(a_f))) and bool(np.all(np.isfinite(b_f)))):
        return {
            "procedure": "tost",
            "mean_diff": None,
            "se": None,
            "df": None,
            "t1": None,
            "t2": None,
            "p1": None,
            "p2": None,
            "p_value": None,
            "ci_low": None,
            "ci_high": None,
            "delta": delta_f,
            "alpha": alpha_f,
            "ci_level": 1.0 - 2.0 * alpha_f,
            "n_ours": n_a,
            "n_ref": n_b,
            "undefined": True,
            "status": "undefined",
            "reason": "non-finite values in distributional sample",
        }

    diff = float(np.mean(a_f) - np.mean(b_f))
    v1 = float(np.var(a_f, ddof=1)) / float(n_a)
    v2 = float(np.var(b_f, ddof=1)) / float(n_b)
    se = math.sqrt(v1 + v2)
    if se == 0.0:
        df = float(n_a + n_b - 2)
        t1 = math.inf if diff > -delta_f else (-math.inf if diff < -delta_f else 0.0)
        t2 = -math.inf if diff < delta_f else (math.inf if diff > delta_f else 0.0)
        p1 = 0.0 if diff > -delta_f else (1.0 if diff < -delta_f else 0.5)
        p2 = 0.0 if diff < delta_f else (1.0 if diff > delta_f else 0.5)
        p_val = max(p1, p2)
        ci_low = diff
        ci_high = diff
    else:
        denom_df = (v1 * v1) / float(n_a - 1) + (v2 * v2) / float(n_b - 1)
        df = ((v1 + v2) ** 2) / denom_df
        t1 = (diff + delta_f) / se
        t2 = (diff - delta_f) / se
        p1 = float(scipy_stats.t.sf(t1, df))
        p2 = float(scipy_stats.t.cdf(t2, df))
        p_val = max(p1, p2)
        t_crit = float(scipy_stats.t.ppf(1.0 - alpha_f, df))
        ci_low = diff - t_crit * se
        ci_high = diff + t_crit * se

    return {
        "procedure": "tost",
        "mean_diff": diff,
        "se": se,
        "df": df,
        "t1": t1,
        "t2": t2,
        "p1": p1,
        "p2": p2,
        "p_value": p_val,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "delta": delta_f,
        "alpha": alpha_f,
        "ci_level": 1.0 - 2.0 * alpha_f,
        "n_ours": n_a,
        "n_ref": n_b,
        "undefined": False,
        "status": "ok",
        "reason": "",
    }
