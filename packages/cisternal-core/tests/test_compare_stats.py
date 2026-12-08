"""Tests for cisternal-core[stats] TOST distributional equivalence."""

from __future__ import annotations

import numpy as np
import pytest
from scipy import stats as sp_stats

from cisternal_core.compare import compare_tost


def test_tost_matches_scipy_welch_tost_on_fixture() -> None:
    rng = np.random.default_rng(99)
    ours = rng.normal(loc=0.02, scale=0.1, size=80)
    ref = rng.normal(loc=0.00, scale=0.12, size=75)
    delta = 0.25
    alpha = 0.05

    res = compare_tost(ours, ref, delta=delta, alpha=alpha)
    assert res["undefined"] is False
    assert res["procedure"] == "tost"
    assert res["n_ours"] == 80 and res["n_ref"] == 75
    assert "achieved_kinds" not in res

    # Hand-computed Welch t-test reference
    diff = float(np.mean(ours) - np.mean(ref))
    v1 = float(np.var(ours, ddof=1)) / len(ours)
    v2 = float(np.var(ref, ddof=1)) / len(ref)
    se = float(np.sqrt(v1 + v2))
    df = (v1 + v2) ** 2 / ((v1**2) / (len(ours) - 1) + (v2**2) / (len(ref) - 1))
    t1 = (diff + delta) / se
    t2 = (diff - delta) / se
    p1 = float(sp_stats.t.sf(t1, df))
    p2 = float(sp_stats.t.cdf(t2, df))
    t_crit = float(sp_stats.t.ppf(1.0 - alpha, df))

    assert res["mean_diff"] == pytest.approx(diff, abs=1e-12)
    assert res["p1"] == pytest.approx(p1, abs=1e-12)
    assert res["p2"] == pytest.approx(p2, abs=1e-12)
    assert res["p_value"] == pytest.approx(max(p1, p2), abs=1e-12)
    assert res["ci_low"] == pytest.approx(diff - t_crit * se, abs=1e-12)
    assert res["ci_high"] == pytest.approx(diff + t_crit * se, abs=1e-12)


def test_tost_non_rejecting_difference_outside_margin_has_high_p() -> None:
    # Wide variance or shifted mean -> p_value > alpha, interval not inside [-delta, +delta]
    ours = np.array([0.4, 0.5, 0.6, 0.45, 0.55], dtype=np.float64)
    ref = np.array([0.0, 0.1, -0.1, 0.05, -0.05], dtype=np.float64)
    res = compare_tost(ours, ref, delta=0.1, alpha=0.05)
    assert res["p_value"] > 0.05
    assert res["ci_high"] > 0.1


def test_nc_tost_guards() -> None:
    x = np.array([1.0, 2.0, 3.0], dtype=np.float64)
    for bad_delta in (float("nan"), float("inf"), 0.0, -0.1, True):
        with pytest.raises(ValueError):
            compare_tost(x, x, delta=bad_delta)  # type: ignore[arg-type]
    for bad_alpha in (float("nan"), float("inf"), 0.0, 0.5, 0.8, True):
        with pytest.raises(ValueError):
            compare_tost(x, x, delta=0.5, alpha=bad_alpha)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        compare_tost(np.array([1, 2, 3], dtype=np.int64), np.array([1, 2, 3], dtype=np.int64), delta=1.0)
    with pytest.raises(ValueError):
        compare_tost(
            np.array([1 + 1j, 2 + 1j], dtype=np.complex128),
            np.array([1 + 0j, 2 + 0j], dtype=np.complex128),
            delta=1.0,
        )
