"""Tests for cisternal-core[numpy] comparison backend: bitwise, tolerance, association, bootstrap."""

from __future__ import annotations

import io
import struct

import numpy as np
import pytest
from scipy import stats as sp_stats

from cisternal_core.compare import (
    ArrayPayload,
    canonical_array_digest_from_npy,
    compare_association,
    compare_bitwise,
    compare_ci_within_margin,
    compare_within_tolerance,
    get_numpy_backend,
    run_backend_comparison,
)


def _payload(name: str, arr: np.ndarray) -> ArrayPayload:
    buf = io.BytesIO()
    np.save(buf, arr, allow_pickle=False)
    raw = buf.getvalue()
    return ArrayPayload(name=name, canonical_digest=canonical_array_digest_from_npy(raw), npy_bytes=raw)


# ---- Bitwise -------------------------------------------------------------------------------------


def test_bitwise_plus_zero_vs_minus_zero_unequal() -> None:
    a = np.array([0.0, 1.0], dtype=np.float32)
    b = np.array([-0.0, 1.0], dtype=np.float32)
    res = compare_bitwise(a, b)
    assert res["equal"] is False
    assert res["n_differing_bytes"] == 1
    assert "achieved_kinds" not in res


def test_bitwise_nan_payloads_differing_unequal() -> None:
    nan1 = np.frombuffer(b"\x01\x00\xc0\x7f", dtype="<f4").copy()
    nan2 = np.frombuffer(b"\x02\x00\xc0\x7f", dtype="<f4").copy()
    res = compare_bitwise(nan1, nan2)
    assert res["equal"] is False
    assert res["n_differing_bytes"] >= 1
    assert res["degenerate"] is True

    mix1 = np.array([1.0, nan1[0]], dtype="<f4")
    mix2 = np.array([1.0, nan2[0]], dtype="<f4")
    res_mix = compare_bitwise(mix1, mix2)
    assert res_mix["equal"] is False
    assert res_mix["degenerate"] is False

    mix1_copy = np.array([1.0, struct.unpack("<f", b"\x01\x00\xc0\x7f")[0]], dtype="<f4")
    assert compare_bitwise(mix1, mix1_copy)["equal"] is True


def test_bitwise_dtype_shape_and_degenerate() -> None:
    a = np.array([1.0, 2.0], dtype=np.float32)
    assert compare_bitwise(a, np.array([1.0, 2.0], dtype=np.float64))["equal"] is False
    assert compare_bitwise(a, np.array([[1.0], [2.0]], dtype=np.float32))["equal"] is False
    empty = np.array([], dtype=np.float32)
    res_empty = compare_bitwise(empty, empty)
    assert res_empty["equal"] is False and res_empty["degenerate"] is True


# ---- Within Tolerance ----------------------------------------------------------------------------


def test_within_tolerance_reference_asymmetry_and_hand_computed() -> None:
    b = np.array([1.0, 10.0], dtype=np.float32)
    a = np.array([1.25, 11.25], dtype=np.float32)
    res_bad = compare_within_tolerance(a, b, atol=0.2, rtol=0.1)
    assert res_bad["within_tolerance"] is False
    assert res_bad["n_exceeding"] == 1
    assert res_bad["max_abs_diff"] == pytest.approx(1.25, abs=1e-6)
    assert res_bad["max_rel_diff"] == pytest.approx(0.25, abs=1e-6)
    assert res_bad["mean_abs_diff"] == pytest.approx(0.75, abs=1e-6)

    res_swapped = compare_within_tolerance(b, a, atol=0.2, rtol=0.1)
    assert res_swapped["within_tolerance"] is True
    assert res_swapped["n_exceeding"] == 0


def test_within_tolerance_guards_nan_inf_negative_int64_complex() -> None:
    a = np.array([0.0], dtype=np.float64)
    b = np.array([1.0], dtype=np.float64)
    for bad_a, bad_r in (
        (float("nan"), 0.0),
        (0.0, float("nan")),
        (float("inf"), 0.0),
        (0.0, float("inf")),
        (-1e-6, 0.0),
        (0.0, -1e-6),
        (True, 0.0),
    ):
        with pytest.raises(ValueError):
            compare_within_tolerance(a, b, atol=bad_a, rtol=bad_r)

    # int64 forbidden in within_tolerance; uint64 exact; complex compares modulus
    i64_a = np.array([2**53 + 1], dtype=np.int64)
    i64_b = np.array([2**53], dtype=np.int64)
    with pytest.raises(ValueError, match="int64"):
        compare_within_tolerance(i64_a, i64_b, atol=0.0, rtol=0.0)

    u_a = np.array([2**63 + 1], dtype=np.uint64)
    u_b = np.array([2**63], dtype=np.uint64)
    assert compare_within_tolerance(u_a, u_b, atol=0.5, rtol=0.0)["within_tolerance"] is False
    assert compare_within_tolerance(u_a, u_b, atol=1.0, rtol=0.0)["within_tolerance"] is True

    c_a = np.array([1.0 + 100.0j], dtype=np.complex128)
    c_b = np.array([1.0 + 0.0j], dtype=np.complex128)
    res_c = compare_within_tolerance(c_a, c_b, atol=1e-4, rtol=1e-4)
    assert res_c["within_tolerance"] is False
    assert res_c["max_abs_diff"] == pytest.approx(100.0)


# ---- Association Statistics ----------------------------------------------------------------------


@pytest.mark.parametrize("method", ["pearson", "spearman", "kendall"])
def test_association_matches_scipy_and_hand_computed(method: str) -> None:
    rng = np.random.default_rng(42)
    x = rng.normal(size=40)
    y = 0.8 * x + 0.3 * rng.normal(size=40)
    res = compare_association(x, y, method=method, alpha=0.05, min_n=3)
    assert res["undefined"] is False
    assert res["status"] == "ok"
    assert res["n"] == 40
    assert "achieved_kinds" not in res

    if method == "pearson":
        expected = float(sp_stats.pearsonr(x, y).statistic)
    elif method == "spearman":
        expected = float(sp_stats.spearmanr(x, y).statistic)
    else:
        expected = float(sp_stats.kendalltau(x, y).statistic)
    assert res["statistic"] == pytest.approx(expected, abs=1e-12)
    assert -1.0 <= res["ci_low"] <= res["statistic"] <= res["ci_high"] <= 1.0


def test_association_tied_ranks_match_scipy() -> None:
    x = np.array([1.0, 2.0, 2.0, 4.0, 5.0, 5.0, 7.0], dtype=np.float64)
    y = np.array([2.0, 1.0, 3.0, 4.0, 5.0, 5.0, 6.0], dtype=np.float64)
    res_s = compare_association(x, y, method="spearman")
    assert res_s["statistic"] == pytest.approx(float(sp_stats.spearmanr(x, y).statistic), abs=1e-12)
    res_k = compare_association(x, y, method="kendall")
    assert res_k["statistic"] == pytest.approx(float(sp_stats.kendalltau(x, y).statistic), abs=1e-12)


@pytest.mark.parametrize("method", ["pearson", "spearman", "kendall"])
def test_nc_all_tied_returns_undefined_never_bogus_number(method: str) -> None:
    const = np.array([3.14, 3.14, 3.14, 3.14, 3.14], dtype=np.float64)
    other = np.array([1.0, 2.0, 3.0, 4.0, 5.0], dtype=np.float64)
    res = compare_association(const, other, method=method)
    assert res["statistic"] is None
    assert res["ci_low"] is None
    assert res["ci_high"] is None
    assert res["undefined"] is True
    assert res["status"] == "undefined"


def test_nc_association_fewer_than_min_n_is_undefined() -> None:
    x = np.array([1.0, 2.0, np.nan, 4.0], dtype=np.float64)
    y = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float64)
    res = compare_association(x, y, method="spearman", min_n=4)
    assert res["statistic"] is None
    assert res["undefined"] is True
    assert res["status"] == "undefined"
    assert res["n"] == 3


def test_nc_association_carry_forward_guards() -> None:
    x = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float64)
    y = np.array([1.0, 2.0, 3.0, 5.0], dtype=np.float64)
    for bad_thresh in (float("nan"), float("inf"), float("-inf"), 1.5, -1.5, True):
        with pytest.raises(ValueError):
            compare_association(x, y, method="spearman", threshold=bad_thresh)  # type: ignore[arg-type]
    for bad_alpha in (float("nan"), float("inf"), 0.0, 1.0, -0.1, True):
        with pytest.raises(ValueError):
            compare_association(x, y, method="spearman", alpha=bad_alpha)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        compare_association(x, y, method="spearman", min_n=2)

    # int64, uint64, complex never silently cast
    with pytest.raises(ValueError):
        compare_association(np.array([1, 2, 3, 4], dtype=np.int64), np.array([1, 2, 3, 4], dtype=np.int64))
    with pytest.raises(ValueError):
        compare_association(np.array([1, 2, 3, 4], dtype=np.uint64), np.array([1, 2, 3, 4], dtype=np.uint64))
    with pytest.raises(ValueError):
        compare_association(
            np.array([1 + 1j, 2 + 2j, 3 + 3j, 4 + 4j], dtype=np.complex128),
            np.array([1 + 0j, 2 + 0j, 3 + 0j, 4 + 0j], dtype=np.complex128),
        )


# ---- ci_within_margin (NumPy Bootstrap Equivalence) ----------------------------------------------


def test_ci_within_margin_bootstrap_equivalence() -> None:
    rng = np.random.default_rng(7)
    ref = rng.normal(loc=0.0, scale=0.1, size=200)
    ours_close = rng.normal(loc=0.01, scale=0.1, size=200)
    res_in = compare_ci_within_margin(ours_close, ref, delta=0.2, alpha=0.05, n_bootstrap=1000, seed=0)
    assert res_in["undefined"] is False
    assert res_in["procedure"] == "ci_within_margin"
    assert res_in["ci_low"] > -0.2 and res_in["ci_high"] < 0.2
    assert res_in["ci_low"] <= res_in["mean_diff"] <= res_in["ci_high"]
    assert res_in["n_ours"] == 200 and res_in["n_ref"] == 200
    assert "achieved_kinds" not in res_in

    ours_far = rng.normal(loc=1.0, scale=0.1, size=200)
    res_out = compare_ci_within_margin(ours_far, ref, delta=0.2, alpha=0.05, n_bootstrap=1000, seed=0)
    assert res_out["ci_low"] > 0.2


def test_nc_ci_within_margin_guards() -> None:
    x = np.array([1.0, 2.0, 3.0], dtype=np.float64)
    for bad_delta in (float("nan"), float("inf"), float("-inf"), 0.0, -0.5, True):
        with pytest.raises(ValueError):
            compare_ci_within_margin(x, x, delta=bad_delta)  # type: ignore[arg-type]
    for bad_alpha in (float("nan"), float("inf"), 0.0, 1.0, True):
        with pytest.raises(ValueError):
            compare_ci_within_margin(x, x, delta=0.5, alpha=bad_alpha)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        compare_ci_within_margin(np.array([1, 2, 3], dtype=np.int64), np.array([1, 2, 3], dtype=np.int64), delta=1.0)
    with pytest.raises(ValueError):
        compare_ci_within_margin(
            np.array([1 + 1j, 2 + 1j], dtype=np.complex128),
            np.array([1 + 0j, 2 + 0j], dtype=np.complex128),
            delta=1.0,
        )


def test_compare_cell_dispatches_all_numpy_kinds() -> None:
    backend = get_numpy_backend()
    rng = np.random.default_rng(123)
    ref_arr = rng.normal(size=50).astype(np.float64)
    ours_arr = (ref_arr + 0.001).astype(np.float64)
    p_o = _payload("out", ours_arr)
    p_r = _payload("out", ref_arr)

    res_tol = run_backend_comparison(backend, [p_o], [p_r], kind="within_tolerance", params={"atol": 0.01, "rtol": 0.0})
    assert res_tol["all_within_tolerance"] is True
    assert "achieved_kinds" not in res_tol

    res_assoc = run_backend_comparison(backend, [p_o], [p_r], kind="association", params={"method": "spearman"})
    assert res_assoc["arrays"]["out"]["statistic"] > 0.99
    assert "achieved_kinds" not in res_assoc

    res_dist = run_backend_comparison(
        backend, [p_o], [p_r], kind="distributional", params={"procedure": "ci_within_margin", "delta": 0.5}
    )
    assert res_dist["arrays"]["out"]["ci_high"] < 0.5
    assert "achieved_kinds" not in res_dist
