"""Default NumPy comparison backend (``cisternal-core[numpy]``, §8.2 contract 7).

CRITICAL: ``numpy`` is imported lazily inside functions so importing ``cisternal_core``
or using ``pack``/``probe``/``schemas`` succeeds when ``numpy`` is not installed.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import io
import math
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from cisternal_core.compare.protocol import (
    STRING_DTYPE,
    ArrayPayload,
    MissingOptionalDependencyError,
    StringArray,
    canonical_array_digest,
    decode_npy_raw,
    decode_string_npz_payload,
)

_STRING_DTYPE = STRING_DTYPE

_ASSOCIATION_ALIASES: Dict[str, str] = {
    "pearson": "pearson",
    "pearson_r": "pearson",
    "pearsonr": "pearson",
    "spearman": "spearman",
    "spearman_rho": "spearman",
    "spearmanr": "spearman",
    "kendall": "kendall",
    "kendall_tau": "kendall",
    "kendalltau": "kendall",
}


def _require_numpy() -> Any:
    try:
        import numpy as np
    except ImportError as exc:
        raise MissingOptionalDependencyError(
            "numpy is required for the NumPy comparison backend; "
            "install with: pip install 'cisternal-core[numpy]'"
        ) from exc
    return np


def _is_string_array(obj: Any) -> bool:
    return (
        getattr(obj, "dtype", None) == _STRING_DTYPE
        and callable(getattr(obj, "payload_bytes", None))
        and hasattr(obj, "shape")
        and hasattr(obj, "size")
    )


def _norm_ppf(p: float) -> float:
    """Inverse standard normal CDF accurate to IEEE-754 float64 precision."""
    if not (0.0 < p < 1.0):
        raise ValueError("Probability p must lie strictly in (0, 1), got {!r}".format(p))
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        x = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    elif p <= phigh:
        q = p - 0.5
        r = q * q
        x = (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
            / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        )
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        x = -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    sqrt2 = math.sqrt(2.0)
    inv_sqrt2pi = 1.0 / math.sqrt(2.0 * math.pi)
    for _ in range(2):
        err = 0.5 * math.erfc(-x / sqrt2) - p
        pdf = inv_sqrt2pi * math.exp(-0.5 * x * x)
        if pdf > 0.0:
            x -= err / pdf
    return x


def _validate_nonneg_finite(val: Any, name: str) -> float:
    if isinstance(val, bool):
        raise ValueError("{} must be a finite non-negative float, got {!r}".format(name, val))
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("{} must be a finite non-negative float, got {!r}".format(name, val)) from exc
    if not math.isfinite(f) or f < 0.0:
        raise ValueError("{} must be finite and non-negative, got {!r}".format(name, val))
    return f


def _validate_positive_finite(val: Any, name: str) -> float:
    if isinstance(val, bool):
        raise ValueError("{} must be a finite positive float, got {!r}".format(name, val))
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("{} must be a finite positive float, got {!r}".format(name, val)) from exc
    if not math.isfinite(f) or f <= 0.0:
        raise ValueError("{} must be finite and strictly positive, got {!r}".format(name, val))
    return f


def _validate_alpha(alpha: Any, *, upper: float = 1.0) -> float:
    if isinstance(alpha, bool):
        raise ValueError("alpha must be a finite float in (0, {}), got {!r}".format(upper, alpha))
    try:
        f = float(alpha)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            "alpha must be a finite float in (0, {}), got {!r}".format(upper, alpha)
        ) from exc
    if not math.isfinite(f) or not (0.0 < f < upper):
        raise ValueError("alpha must lie strictly in (0, {}), got {!r}".format(upper, alpha))
    return f


def _le_c_contiguous(np: Any, arr: Any) -> Any:
    arr = np.asarray(arr)
    if arr.dtype.byteorder == ">":
        arr = arr.astype(arr.dtype.newbyteorder("<"), copy=True)
    return np.ascontiguousarray(arr)


def _validate_bool_bytes(np: Any, arr: Any, side: str) -> None:
    if arr.dtype.kind == "b":
        raw = np.frombuffer(arr.tobytes("C"), dtype=np.uint8)
        if raw.size and int(np.max(raw)) > 1:
            raise ValueError("bool (|b1) array on {} contains byte values outside {{0, 1}}".format(side))


def _compare_bitwise_strings(ours: Any, ref: Any) -> Dict[str, Any]:
    if ours.shape != ref.shape:
        p_a = ours.payload_bytes()
        p_b = ref.payload_bytes()
        return {
            "equal": False,
            "dtype_ours": _STRING_DTYPE,
            "dtype_ref": _STRING_DTYPE,
            "shape_ours": list(ours.shape),
            "shape_ref": list(ref.shape),
            "n_differing_bytes": 0,
            "n_bytes": max(len(p_a), len(p_b)),
            "degenerate": False,
            "reason": "shape mismatch: ours={} vs ref={}".format(ours.shape, ref.shape),
        }
    p_a = ours.payload_bytes()
    p_b = ref.payload_bytes()
    if ours.size == 0:
        return {
            "equal": False,
            "dtype_ours": _STRING_DTYPE,
            "dtype_ref": _STRING_DTYPE,
            "shape_ours": list(ours.shape),
            "shape_ref": list(ref.shape),
            "n_differing_bytes": 0,
            "n_bytes": len(p_b),
            "degenerate": True,
            "reason": "degenerate empty array (0 elements)",
        }
    min_len = min(len(p_a), len(p_b))
    n_diff = sum(1 for i in range(min_len) if p_a[i] != p_b[i]) + abs(len(p_a) - len(p_b))
    return {
        "equal": p_a == p_b,
        "dtype_ours": _STRING_DTYPE,
        "dtype_ref": _STRING_DTYPE,
        "shape_ours": list(ours.shape),
        "shape_ref": list(ref.shape),
        "n_differing_bytes": n_diff,
        "n_bytes": max(len(p_a), len(p_b)),
        "degenerate": False,
        "reason": "" if p_a == p_b else "{} byte(s) differ in str.utf8 payload".format(n_diff),
    }


def _nonfinite_pattern_matches(np: Any, a: Any, b: Any, mask: Any) -> bool:
    if np.iscomplexobj(a) or np.iscomplexobj(b):
        ac = a.astype(np.complex128)
        bc = b.astype(np.complex128)
        return (
            _nonfinite_pattern_matches(np, ac.real, bc.real, mask)
            and _nonfinite_pattern_matches(np, ac.imag, bc.imag, mask)
        )
    a_sub = a[mask]
    b_sub = b[mask]
    return bool(
        np.array_equal(np.isnan(a_sub), np.isnan(b_sub))
        and np.array_equal(np.isposinf(a_sub), np.isposinf(b_sub))
        and np.array_equal(np.isneginf(a_sub), np.isneginf(b_sub))
    )


def _exact_int_abs_diff(np: Any, a: Any, b: Any) -> Tuple[Any, bool]:
    a_u64 = a.dtype == np.uint64
    b_u64 = b.dtype == np.uint64
    if not a_u64 and not b_u64:
        ai = a.astype(np.int64)
        bi = b.astype(np.int64)
        hi = np.maximum(ai, bi).astype(np.uint64)
        lo = np.minimum(ai, bi).astype(np.uint64)
        return hi - lo, True
    if a_u64 and b_u64:
        return np.maximum(a, b) - np.minimum(a, b), True
    u_arr, s_arr = (a, b) if a_u64 else (b, a)
    if s_arr.dtype.kind == "u" or not np.any(s_arr < 0):
        u2 = s_arr.astype(np.uint64)
        return np.maximum(u_arr, u2) - np.minimum(u_arr, u2), True
    flat_diffs = [abs(int(x) - int(y)) for x, y in zip(a.ravel().tolist(), b.ravel().tolist())]
    return np.array(flat_diffs, dtype=object).reshape(a.shape), False


def _reject_exact_only_dtype(np: Any, arr: Any, side: str) -> None:
    if _is_string_array(arr):
        raise ValueError(
            "within_tolerance is forbidden for str.utf8 ({}); only bitwise or behavioural apply".format(
                side
            )
        )
    if arr.dtype.kind == "b":
        raise ValueError(
            "within_tolerance is forbidden for bool (|b1) ({}); only bitwise or behavioural apply".format(
                side
            )
        )
    if arr.dtype == np.int64:
        raise ValueError(
            "within_tolerance is forbidden for int64 (<i8) ({}); only bitwise or behavioural apply".format(
                side
            )
        )
    if arr.dtype.kind in ("U", "S", "T"):
        raise ValueError(
            "within_tolerance is forbidden for string dtype {!r} ({})".format(arr.dtype.str, side)
        )


def _reject_stats_unsupported_dtype(np: Any, arr: Any, side: str, op: str) -> None:
    if _is_string_array(arr):
        raise ValueError("{} is forbidden for str.utf8 ({})".format(op, side))
    if arr.dtype.kind == "b":
        raise ValueError("{} is forbidden for bool (|b1) ({})".format(op, side))
    if arr.dtype in (np.int64, np.uint64):
        raise ValueError(
            "{} refuses {} ({}) to prevent silent float64 precision loss".format(
                op, arr.dtype.str, side
            )
        )
    if np.iscomplexobj(arr):
        raise ValueError(
            "{} refuses complex dtype {} ({}) to prevent silent imaginary-part loss".format(
                op, arr.dtype.str, side
            )
        )
    if arr.dtype.kind in ("U", "S", "T"):
        raise ValueError("{} is forbidden for string dtype {!r} ({})".format(op, arr.dtype.str, side))


def _average_ranks(np: Any, arr: Any) -> Any:
    """Assign average ranks (1-based) matching ``scipy.stats.rankdata(..., method='average')``."""
    n = arr.size
    sorter = np.argsort(arr, kind="mergesort")
    sorted_vals = arr[sorter]
    diff = np.empty(n, dtype=bool)
    diff[0] = True
    diff[1:] = sorted_vals[1:] != sorted_vals[:-1]
    group_starts = np.flatnonzero(diff)
    group_ends = np.empty_like(group_starts)
    group_ends[:-1] = group_starts[1:]
    group_ends[-1] = n
    avg_ranks_per_group = 0.5 * (group_starts + 1 + group_ends)
    group_ids = np.cumsum(diff) - 1
    ranks_sorted = avg_ranks_per_group[group_ids]
    ranks = np.empty(n, dtype=np.float64)
    ranks[sorter] = ranks_sorted
    return ranks


def _pearson_scalar(np: Any, x: Any, y: Any) -> float:
    xm = x - np.mean(x)
    ym = y - np.mean(y)
    denom = math.sqrt(float(np.dot(xm, xm)) * float(np.dot(ym, ym)))
    if denom == 0.0:
        raise ZeroDivisionError("zero variance in Pearson computation")
    r = float(np.dot(xm, ym)) / denom
    return max(-1.0, min(1.0, r))


def _fisher_z_ci(r: float, n: int, alpha: float) -> Tuple[float, float]:
    if abs(r) >= 1.0:
        return (r, r)
    if n <= 3:
        return (-1.0, 1.0)
    z = math.atanh(r)
    se = 1.0 / math.sqrt(float(n - 3))
    z_crit = _norm_ppf(1.0 - 0.5 * alpha)
    return (math.tanh(z - z_crit * se), math.tanh(z + z_crit * se))


class _FenwickTree:
    """1-indexed Fenwick (Binary Indexed) tree for O(log M) prefix frequency sums."""

    def __init__(self, size: int) -> None:
        self._size = size
        self._tree = [0] * (size + 1)

    def add(self, idx: int, delta: int = 1) -> None:
        while idx <= self._size:
            self._tree[idx] += delta
            idx += idx & -idx

    def query(self, idx: int) -> int:
        total = 0
        while idx > 0:
            total += self._tree[idx]
            idx -= idx & -idx
        return total


def _kendall_tau_b(np: Any, x: Any, y: Any) -> Tuple[float, int, int, int]:
    """Compute exact Kendall's tau-b in O(n log n) with tie handling."""
    n = int(x.size)
    n0 = n * (n - 1) // 2
    _, x_counts = np.unique(x, return_counts=True)
    _, y_counts = np.unique(y, return_counts=True)
    n1 = int(np.sum(x_counts * (x_counts - 1) // 2))
    n2 = int(np.sum(y_counts * (y_counts - 1) // 2))
    denom = math.sqrt(float(n0 - n1) * float(n0 - n2))
    if denom == 0.0:
        raise ZeroDivisionError("zero variance in Kendall tau-b")

    order = np.lexsort((y, x))
    xs = x[order]
    ys = y[order]
    _, y_inv = np.unique(ys, return_inverse=True)
    y_ranks = (y_inv + 1).tolist()
    max_rank = int(y_inv.max()) + 1
    bit = _FenwickTree(max_rank)

    concordant = 0
    discordant = 0
    total_inserted = 0
    i = 0
    xs_list = xs.tolist()
    while i < n:
        j = i + 1
        xi = xs_list[i]
        while j < n and xs_list[j] == xi:
            j += 1
        # Query before inserting any member of this equal-x group.
        for k in range(i, j):
            rk = y_ranks[k]
            less = bit.query(rk - 1)
            le = bit.query(rk)
            concordant += less
            discordant += total_inserted - le
        for k in range(i, j):
            bit.add(y_ranks[k], 1)
            total_inserted += 1
        i = j

    tau = float(concordant - discordant) / denom
    return max(-1.0, min(1.0, tau)), n0, n1, n2


def _kendall_asymptotic_ci(
    np: Any, x: Any, y: Any, tau: float, n0: int, n1: int, n2: int, alpha: float
) -> Tuple[float, float]:
    n = int(x.size)
    if abs(tau) >= 1.0 or n <= 3:
        return (tau, tau) if abs(tau) >= 1.0 else (-1.0, 1.0)
    # Compute per-element concordance scores S_i in chunks to bound memory.
    scores = np.zeros(n, dtype=np.float64)
    chunk = 512
    for start in range(0, n, chunk):
        end = min(start + chunk, n)
        dx = x[start:end, None] - x[None, :]
        dy = y[start:end, None] - y[None, :]
        prod = np.sign(dx) * np.sign(dy)
        scores[start:end] = np.sum(prod, axis=1)
    s_mean = float(np.mean(scores))
    s_var = float(np.sum((scores - s_mean) ** 2))
    scale = math.sqrt((1.0 - n1 / float(n0)) * (1.0 - n2 / float(n0)))
    var_tau = (4.0 * s_var) / (float(n) * float(n - 1) ** 3 * (scale**2))
    se = math.sqrt(max(0.0, var_tau))
    z_crit = _norm_ppf(1.0 - 0.5 * alpha)
    return max(-1.0, min(tau, tau - z_crit * se)), min(1.0, max(tau, tau + z_crit * se))


class NumPyComparisonBackend:
    """Comparison backend using NumPy (and SciPy lazily for ``tost``)."""

    def backend_identity(self) -> Dict[str, str]:
        np = _require_numpy()
        file_path = Path(__file__).resolve()
        file_sha = hashlib.sha256(file_path.read_bytes()).hexdigest()
        try:
            dist_ver = importlib.metadata.version("cisternal-core")
        except importlib.metadata.PackageNotFoundError:
            from cisternal_core import __version__

            dist_ver = __version__
        return {
            "name": "numpy",
            "distribution": "cisternal-core",
            "version": dist_ver,
            "numpy_version": str(np.__version__),
            "file_sha256": file_sha,
        }

    def compare_bitwise(
        self,
        ours: Any,
        ref: Any,
        *,
        allow_all_nonfinite_matching_masks: bool = False,
    ) -> Dict[str, Any]:
        """Compare raw little-endian C-order bytes of ``ours`` and ``ref``."""
        np = _require_numpy()
        if _is_string_array(ours) and _is_string_array(ref):
            return _compare_bitwise_strings(ours, ref)
        if _is_string_array(ours) or _is_string_array(ref):
            dt_o = _STRING_DTYPE if _is_string_array(ours) else np.asarray(ours).dtype.str
            dt_r = _STRING_DTYPE if _is_string_array(ref) else np.asarray(ref).dtype.str
            sh_o = list(ours.shape) if _is_string_array(ours) else list(np.asarray(ours).shape)
            sh_r = list(ref.shape) if _is_string_array(ref) else list(np.asarray(ref).shape)
            return {
                "equal": False,
                "dtype_ours": dt_o,
                "dtype_ref": dt_r,
                "shape_ours": sh_o,
                "shape_ref": sh_r,
                "n_differing_bytes": 0,
                "n_bytes": 0,
                "degenerate": False,
                "reason": "dtype mismatch: ours={} vs ref={}".format(dt_o, dt_r),
            }

        a = _le_c_contiguous(np, ours)
        b = _le_c_contiguous(np, ref)
        if a.dtype.kind in ("U", "S", "T") or b.dtype.kind in ("U", "S", "T"):
            raise ValueError("NumPy string arrays (<U/|S) are forbidden; use str.utf8")
        _validate_bool_bytes(np, a, "ours")
        _validate_bool_bytes(np, b, "ref")
        if a.dtype != b.dtype:
            return {
                "equal": False,
                "dtype_ours": a.dtype.str,
                "dtype_ref": b.dtype.str,
                "shape_ours": list(a.shape),
                "shape_ref": list(b.shape),
                "n_differing_bytes": 0,
                "n_bytes": max(a.nbytes, b.nbytes),
                "degenerate": False,
                "reason": "dtype mismatch: ours={} vs ref={}".format(a.dtype.str, b.dtype.str),
            }
        if a.shape != b.shape:
            return {
                "equal": False,
                "dtype_ours": a.dtype.str,
                "dtype_ref": b.dtype.str,
                "shape_ours": list(a.shape),
                "shape_ref": list(b.shape),
                "n_differing_bytes": 0,
                "n_bytes": max(a.nbytes, b.nbytes),
                "degenerate": False,
                "reason": "shape mismatch: ours={} vs ref={}".format(a.shape, b.shape),
            }
        a_bytes = np.frombuffer(a.tobytes("C"), dtype=np.uint8)
        b_bytes = np.frombuffer(b.tobytes("C"), dtype=np.uint8)
        n_diff = int(np.count_nonzero(a_bytes != b_bytes))
        if b.size == 0:
            return {
                "equal": False,
                "dtype_ours": a.dtype.str,
                "dtype_ref": b.dtype.str,
                "shape_ours": list(a.shape),
                "shape_ref": list(b.shape),
                "n_differing_bytes": 0,
                "n_bytes": 0,
                "degenerate": True,
                "reason": "degenerate empty array (0 elements)",
            }
        if (
            not allow_all_nonfinite_matching_masks
            and (np.issubdtype(b.dtype, np.floating) or np.issubdtype(b.dtype, np.complexfloating))
            and not np.any(np.isfinite(b))
        ):
            return {
                "equal": False,
                "dtype_ours": a.dtype.str,
                "dtype_ref": b.dtype.str,
                "shape_ours": list(a.shape),
                "shape_ref": list(b.shape),
                "n_differing_bytes": n_diff,
                "n_bytes": int(b_bytes.size),
                "degenerate": True,
                "reason": "degenerate all-nonfinite reference array",
            }
        return {
            "equal": n_diff == 0,
            "dtype_ours": a.dtype.str,
            "dtype_ref": b.dtype.str,
            "shape_ours": list(a.shape),
            "shape_ref": list(b.shape),
            "n_differing_bytes": n_diff,
            "n_bytes": int(b_bytes.size),
            "degenerate": False,
            "reason": "" if n_diff == 0 else "{} of {} byte(s) differ".format(n_diff, b_bytes.size),
        }

    def compare_within_tolerance(
        self,
        ours: Any,
        ref: Any,
        *,
        atol: float,
        rtol: float,
        allow_all_nonfinite_matching_masks: bool = False,
    ) -> Dict[str, Any]:
        """Compare ``abs(a - b) <= atol + rtol * abs(b)`` with ``b`` as reference."""
        np = _require_numpy()
        atol_f = _validate_nonneg_finite(atol, "atol")
        rtol_f = _validate_nonneg_finite(rtol, "rtol")
        if _is_string_array(ours):
            _reject_exact_only_dtype(np, ours, "ours")
        if _is_string_array(ref):
            _reject_exact_only_dtype(np, ref, "ref")
        a = np.asarray(ours)
        b = np.asarray(ref)
        _reject_exact_only_dtype(np, a, "ours")
        _reject_exact_only_dtype(np, b, "ref")

        base_meta: Dict[str, Any] = {
            "atol": atol_f,
            "rtol": rtol_f,
            "dtype_ours": a.dtype.str,
            "dtype_ref": b.dtype.str,
            "shape_ours": list(a.shape),
            "shape_ref": list(b.shape),
        }
        if a.shape != b.shape:
            return {
                **base_meta,
                "within_tolerance": False,
                "max_abs_diff": None,
                "max_rel_diff": None,
                "mean_abs_diff": None,
                "n_exceeding": int(max(a.size, b.size)),
                "n_elements": int(b.size),
                "nonfinite_mismatch": False,
                "degenerate": False,
                "dtype_mismatch": False,
                "reason": "shape mismatch: ours={} vs ref={}".format(a.shape, b.shape),
            }
        if a.dtype.newbyteorder("<") != b.dtype.newbyteorder("<"):
            return {
                **base_meta,
                "within_tolerance": False,
                "max_abs_diff": None,
                "max_rel_diff": None,
                "mean_abs_diff": None,
                "n_exceeding": int(b.size),
                "n_elements": int(b.size),
                "nonfinite_mismatch": False,
                "degenerate": False,
                "dtype_mismatch": True,
                "reason": "dtype mismatch: ours={} vs ref={}".format(a.dtype.str, b.dtype.str),
            }

        is_complex = np.iscomplexobj(a) or np.iscomplexobj(b)
        is_exact_int = (
            not is_complex
            and a.dtype.kind in ("i", "u", "b")
            and b.dtype.kind in ("i", "u", "b")
        )
        if is_exact_int:
            if b.size == 0:
                return {
                    **base_meta,
                    "within_tolerance": False,
                    "max_abs_diff": None,
                    "max_rel_diff": None,
                    "mean_abs_diff": None,
                    "n_exceeding": 0,
                    "n_elements": 0,
                    "nonfinite_mismatch": False,
                    "degenerate": True,
                    "dtype_mismatch": False,
                    "reason": "degenerate empty array (0 elements)",
                }
            diffs, is_u64 = _exact_int_abs_diff(np, a, b)
            b_abs_float = np.abs(b.astype(np.float64))
            bound = atol_f + rtol_f * b_abs_float
            if is_u64:
                max_u64_float = float(2**64)
                floor_b = np.floor(bound)
                never_exceed = ~np.isfinite(bound) | (floor_b >= max_u64_float)
                safe_floor = np.where(never_exceed, 0.0, np.maximum(floor_b, 0.0)).astype(np.uint64)
                exceed = (~never_exceed) & (diffs > safe_floor)
            else:
                b_list = b.ravel().tolist()
                d_list = diffs.ravel().tolist()
                exceed_list = [
                    d > math.floor(atol_f + rtol_f * abs(int(bv)))
                    if math.isfinite(atol_f + rtol_f * abs(int(bv)))
                    else False
                    for d, bv in zip(d_list, b_list)
                ]
                exceed = np.array(exceed_list, dtype=bool)
            n_exceed = int(np.count_nonzero(exceed))
            abs_diff_f = diffs.astype(np.float64)
            nonzero_b = b_abs_float > 0
            rel_diff = np.where(nonzero_b, abs_diff_f / np.where(nonzero_b, b_abs_float, 1.0), 0.0)
            return {
                **base_meta,
                "within_tolerance": n_exceed == 0,
                "max_abs_diff": float(np.max(abs_diff_f)),
                "max_rel_diff": float(np.max(rel_diff)),
                "mean_abs_diff": float(np.mean(abs_diff_f)),
                "n_exceeding": n_exceed,
                "n_elements": int(b.size),
                "nonfinite_mismatch": False,
                "degenerate": False,
                "dtype_mismatch": False,
                "reason": "" if n_exceed == 0 else "{} element(s) exceed tolerance band".format(n_exceed),
            }

        a_cmp = a.astype(np.complex128) if is_complex else a.astype(np.float64)
        b_cmp = b.astype(np.complex128) if is_complex else b.astype(np.float64)
        fin_a = np.isfinite(a_cmp)
        fin_b = np.isfinite(b_cmp)
        if not np.array_equal(fin_a, fin_b):
            n_bad = int(np.count_nonzero(fin_a != fin_b))
            return {
                **base_meta,
                "within_tolerance": False,
                "max_abs_diff": None,
                "max_rel_diff": None,
                "mean_abs_diff": None,
                "n_exceeding": n_bad,
                "n_elements": int(b_cmp.size),
                "nonfinite_mismatch": True,
                "degenerate": False,
                "dtype_mismatch": False,
                "reason": "non-finite mask mismatch on {} element(s)".format(n_bad),
            }
        nonfin_mask = ~fin_b
        if np.any(nonfin_mask) and not _nonfinite_pattern_matches(np, a_cmp, b_cmp, nonfin_mask):
            return {
                **base_meta,
                "within_tolerance": False,
                "max_abs_diff": None,
                "max_rel_diff": None,
                "mean_abs_diff": None,
                "n_exceeding": int(np.count_nonzero(nonfin_mask)),
                "n_elements": int(b_cmp.size),
                "nonfinite_mismatch": True,
                "degenerate": False,
                "dtype_mismatch": False,
                "reason": "non-finite values differ between NaN/+inf/-inf",
            }
        if b_cmp.size == 0:
            return {
                **base_meta,
                "within_tolerance": False,
                "max_abs_diff": None,
                "max_rel_diff": None,
                "mean_abs_diff": None,
                "n_exceeding": 0,
                "n_elements": 0,
                "nonfinite_mismatch": False,
                "degenerate": True,
                "dtype_mismatch": False,
                "reason": "degenerate empty array (0 elements)",
            }
        if not np.any(fin_b):
            if allow_all_nonfinite_matching_masks:
                return {
                    **base_meta,
                    "within_tolerance": True,
                    "max_abs_diff": None,
                    "max_rel_diff": None,
                    "mean_abs_diff": None,
                    "n_exceeding": 0,
                    "n_elements": int(b_cmp.size),
                    "nonfinite_mismatch": False,
                    "degenerate": False,
                    "dtype_mismatch": False,
                    "reason": "",
                }
            return {
                **base_meta,
                "within_tolerance": False,
                "max_abs_diff": None,
                "max_rel_diff": None,
                "mean_abs_diff": None,
                "n_exceeding": 0,
                "n_elements": int(b_cmp.size),
                "nonfinite_mismatch": False,
                "degenerate": True,
                "dtype_mismatch": False,
                "reason": "degenerate all-nonfinite reference array",
            }
        a_fin = a_cmp[fin_b]
        b_fin = b_cmp[fin_b]
        abs_diff = np.abs(a_fin - b_fin)
        abs_b = np.abs(b_fin)
        bound = atol_f + rtol_f * abs_b
        n_exceed = int(np.count_nonzero(abs_diff > bound))
        nonzero_b = abs_b > 0
        rel_diff = np.where(nonzero_b, abs_diff / np.where(nonzero_b, abs_b, 1.0), 0.0)
        return {
            **base_meta,
            "within_tolerance": n_exceed == 0,
            "max_abs_diff": float(np.max(abs_diff)),
            "max_rel_diff": float(np.max(rel_diff)),
            "mean_abs_diff": float(np.mean(abs_diff)),
            "n_exceeding": n_exceed,
            "n_elements": int(b_cmp.size),
            "nonfinite_mismatch": False,
            "degenerate": False,
            "dtype_mismatch": False,
            "reason": "" if n_exceed == 0 else "{} element(s) exceed tolerance band".format(n_exceed),
        }

    def compare_association(
        self,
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
        """Compute Pearson, Spearman, or Kendall association statistic and confidence interval."""
        np = _require_numpy()
        norm_method = _ASSOCIATION_ALIASES.get(str(method).strip().lower())
        if norm_method is None:
            raise ValueError(
                "Unsupported association method {!r}; expected pearson, spearman, or kendall".format(
                    method
                )
            )
        alpha_f = _validate_alpha(alpha, upper=1.0)
        if isinstance(min_n, bool) or not isinstance(min_n, int) or min_n < 3:
            raise ValueError("min_n must be an integer >= 3, got {!r}".format(min_n))
        if threshold is not None:
            if isinstance(threshold, bool):
                raise ValueError("threshold must be a finite float in [-1, 1], got {!r}".format(threshold))
            try:
                thresh_f = float(threshold)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    "threshold must be a finite float in [-1, 1], got {!r}".format(threshold)
                ) from exc
            if not math.isfinite(thresh_f) or not (-1.0 <= thresh_f <= 1.0):
                raise ValueError("threshold must be finite in [-1, 1], got {!r}".format(threshold))
        if isinstance(n_bootstrap, bool) or not isinstance(n_bootstrap, int) or n_bootstrap < 100:
            raise ValueError("n_bootstrap must be an integer >= 100, got {!r}".format(n_bootstrap))

        if _is_string_array(ours):
            _reject_stats_unsupported_dtype(np, ours, "ours", "association")
        if _is_string_array(ref):
            _reject_stats_unsupported_dtype(np, ref, "ref", "association")
        a = np.asarray(ours)
        b = np.asarray(ref)
        _reject_stats_unsupported_dtype(np, a, "ours", "association")
        _reject_stats_unsupported_dtype(np, b, "ref", "association")

        if a.shape != b.shape:
            return {
                "method": norm_method,
                "statistic": None,
                "ci_low": None,
                "ci_high": None,
                "alpha": alpha_f,
                "n": 0,
                "n_total": int(max(a.size, b.size)),
                "undefined": True,
                "status": "undefined",
                "reason": "shape mismatch: ours={} vs ref={}".format(a.shape, b.shape),
            }

        a_flat = a.astype(np.float64).ravel()
        b_flat = b.astype(np.float64).ravel()
        usable = np.isfinite(a_flat) & np.isfinite(b_flat)
        a_u = a_flat[usable]
        b_u = b_flat[usable]
        n = int(a_u.size)

        if n < min_n:
            return {
                "method": norm_method,
                "statistic": None,
                "ci_low": None,
                "ci_high": None,
                "alpha": alpha_f,
                "n": n,
                "n_total": int(a_flat.size),
                "undefined": True,
                "status": "undefined",
                "reason": "statistic_undefined: usable pairs n={} < min_n={}".format(n, min_n),
            }

        if np.unique(a_u).size <= 1 or np.unique(b_u).size <= 1:
            return {
                "method": norm_method,
                "statistic": None,
                "ci_low": None,
                "ci_high": None,
                "alpha": alpha_f,
                "n": n,
                "n_total": int(a_flat.size),
                "undefined": True,
                "status": "undefined",
                "reason": "statistic_undefined: all-tied or zero-variance input",
            }

        if norm_method == "pearson":
            stat_val = _pearson_scalar(np, a_u, b_u)
            resolved_ci = ci_method or "fisher_z"
            if resolved_ci == "fisher_z":
                ci_low, ci_high = _fisher_z_ci(stat_val, n, alpha_f)
            elif resolved_ci == "bootstrap":
                ci_low, ci_high = self._bootstrap_assoc_ci(
                    np, a_u, b_u, norm_method, alpha_f, n_bootstrap, seed
                )
            else:
                raise ValueError("Unsupported ci_method {!r}".format(ci_method))
        elif norm_method == "spearman":
            ra = _average_ranks(np, a_u)
            rb = _average_ranks(np, b_u)
            stat_val = _pearson_scalar(np, ra, rb)
            resolved_ci = ci_method or "fisher_z"
            if resolved_ci == "fisher_z":
                ci_low, ci_high = _fisher_z_ci(stat_val, n, alpha_f)
            elif resolved_ci == "bootstrap":
                ci_low, ci_high = self._bootstrap_assoc_ci(
                    np, a_u, b_u, norm_method, alpha_f, n_bootstrap, seed
                )
            else:
                raise ValueError("Unsupported ci_method {!r}".format(ci_method))
        else:
            stat_val, n0, n1, n2 = _kendall_tau_b(np, a_u, b_u)
            resolved_ci = ci_method or "asymptotic"
            if resolved_ci == "asymptotic":
                ci_low, ci_high = _kendall_asymptotic_ci(
                    np, a_u, b_u, stat_val, n0, n1, n2, alpha_f
                )
            elif resolved_ci == "bootstrap":
                ci_low, ci_high = self._bootstrap_assoc_ci(
                    np, a_u, b_u, norm_method, alpha_f, n_bootstrap, seed
                )
            else:
                raise ValueError("Unsupported ci_method {!r}".format(ci_method))

        return {
            "method": norm_method,
            "statistic": float(stat_val),
            "ci_low": float(ci_low),
            "ci_high": float(ci_high),
            "ci_method": resolved_ci,
            "alpha": alpha_f,
            "ci_level": 1.0 - alpha_f,
            "n": n,
            "n_total": int(a_flat.size),
            "undefined": False,
            "status": "ok",
            "reason": "",
        }

    def _bootstrap_assoc_ci(
        self,
        np: Any,
        a_u: Any,
        b_u: Any,
        method: str,
        alpha: float,
        n_bootstrap: int,
        seed: int,
    ) -> Tuple[float, float]:
        rng = np.random.default_rng(seed)
        n = int(a_u.size)
        vals = []
        for _ in range(n_bootstrap):
            idx = rng.integers(0, n, size=n)
            ax = a_u[idx]
            bx = b_u[idx]
            if np.unique(ax).size <= 1 or np.unique(bx).size <= 1:
                continue
            if method == "pearson":
                vals.append(_pearson_scalar(np, ax, bx))
            elif method == "spearman":
                vals.append(_pearson_scalar(np, _average_ranks(np, ax), _average_ranks(np, bx)))
            else:
                tau, _, _, _ = _kendall_tau_b(np, ax, bx)
                vals.append(tau)
        if not vals:
            return (-1.0, 1.0)
        arr = np.asarray(vals, dtype=np.float64)
        return (
            float(np.quantile(arr, 0.5 * alpha)),
            float(np.quantile(arr, 1.0 - 0.5 * alpha)),
        )

    def compare_ci_within_margin(
        self,
        ours: Any,
        ref: Any,
        *,
        delta: float,
        alpha: float = 0.05,
        n_bootstrap: int = 2000,
        seed: int = 0,
    ) -> Dict[str, Any]:
        """Compute NumPy percentile bootstrap CI for ``mean(ours) - mean(ref)`` against ``delta``."""
        np = _require_numpy()
        delta_f = _validate_positive_finite(delta, "delta")
        alpha_f = _validate_alpha(alpha, upper=1.0)
        if isinstance(n_bootstrap, bool) or not isinstance(n_bootstrap, int) or n_bootstrap < 100:
            raise ValueError("n_bootstrap must be an integer >= 100, got {!r}".format(n_bootstrap))

        if _is_string_array(ours):
            _reject_stats_unsupported_dtype(np, ours, "ours", "ci_within_margin")
        if _is_string_array(ref):
            _reject_stats_unsupported_dtype(np, ref, "ref", "ci_within_margin")
        a = np.asarray(ours)
        b = np.asarray(ref)
        _reject_stats_unsupported_dtype(np, a, "ours", "ci_within_margin")
        _reject_stats_unsupported_dtype(np, b, "ref", "ci_within_margin")

        a_f = a.astype(np.float64).ravel()
        b_f = b.astype(np.float64).ravel()
        if a_f.size == 0 or b_f.size == 0:
            return {
                "procedure": "ci_within_margin",
                "mean_diff": None,
                "ci_low": None,
                "ci_high": None,
                "delta": delta_f,
                "alpha": alpha_f,
                "ci_level": 1.0 - alpha_f,
                "n_ours": int(a_f.size),
                "n_ref": int(b_f.size),
                "n_bootstrap": n_bootstrap,
                "undefined": True,
                "status": "undefined",
                "reason": "empty sample in ci_within_margin",
            }
        if not (bool(np.all(np.isfinite(a_f))) and bool(np.all(np.isfinite(b_f)))):
            return {
                "procedure": "ci_within_margin",
                "mean_diff": None,
                "ci_low": None,
                "ci_high": None,
                "delta": delta_f,
                "alpha": alpha_f,
                "ci_level": 1.0 - alpha_f,
                "n_ours": int(a_f.size),
                "n_ref": int(b_f.size),
                "n_bootstrap": n_bootstrap,
                "undefined": True,
                "status": "undefined",
                "reason": "non-finite values in distributional sample",
            }

        rng = np.random.default_rng(seed)
        n_a = int(a_f.size)
        n_b = int(b_f.size)
        boot_diffs = np.empty(n_bootstrap, dtype=np.float64)
        chunk = 500
        for start in range(0, n_bootstrap, chunk):
            k = min(chunk, n_bootstrap - start)
            idx_a = rng.integers(0, n_a, size=(k, n_a))
            idx_b = rng.integers(0, n_b, size=(k, n_b))
            boot_diffs[start : start + k] = np.mean(a_f[idx_a], axis=1) - np.mean(
                b_f[idx_b], axis=1
            )

        mean_diff = float(np.mean(a_f) - np.mean(b_f))
        ci_low = float(np.quantile(boot_diffs, 0.5 * alpha_f))
        ci_high = float(np.quantile(boot_diffs, 1.0 - 0.5 * alpha_f))
        return {
            "procedure": "ci_within_margin",
            "mean_diff": mean_diff,
            "ci_low": ci_low,
            "ci_high": ci_high,
            "delta": delta_f,
            "alpha": alpha_f,
            "ci_level": 1.0 - alpha_f,
            "n_ours": n_a,
            "n_ref": n_b,
            "n_bootstrap": n_bootstrap,
            "undefined": False,
            "status": "ok",
            "reason": "",
        }

    def compare_tost(
        self,
        ours: Any,
        ref: Any,
        *,
        delta: float,
        alpha: float = 0.05,
    ) -> Dict[str, Any]:
        """Run Welch Two One-Sided Tests (requires ``cisternal-core[stats]``)."""
        from cisternal_core.compare.stats_backend import compare_tost as _tost

        return _tost(ours, ref, delta=delta, alpha=alpha)

    def compare_cell(
        self,
        ours: Sequence[ArrayPayload],
        ref: Sequence[ArrayPayload],
        *,
        kind: str,
        params: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Compare named array payloads for one cell and return raw statistics only."""
        np = _require_numpy()
        cfg = dict(params or {})
        ours_map = self._decode_payloads(np, ours, "ours")
        ref_map = self._decode_payloads(np, ref, "ref")
        if set(ours_map) != set(ref_map):
            return {
                "kind": kind,
                "names_mismatch": True,
                "ours_names": sorted(ours_map),
                "ref_names": sorted(ref_map),
                "arrays": {},
            }

        per_array: Dict[str, Dict[str, Any]] = {}
        for name in sorted(ours_map):
            a = ours_map[name]
            b = ref_map[name]
            if kind == "bitwise":
                per_array[name] = self.compare_bitwise(
                    a,
                    b,
                    allow_all_nonfinite_matching_masks=bool(
                        cfg.get("allow_all_nonfinite_matching_masks", False)
                    ),
                )
            elif kind == "within_tolerance":
                if "atol" not in cfg or "rtol" not in cfg:
                    raise ValueError("within_tolerance requires 'atol' and 'rtol' in params")
                per_array[name] = self.compare_within_tolerance(
                    a,
                    b,
                    atol=cfg["atol"],
                    rtol=cfg["rtol"],
                    allow_all_nonfinite_matching_masks=bool(
                        cfg.get("allow_all_nonfinite_matching_masks", False)
                    ),
                )
            elif kind == "association":
                per_array[name] = self.compare_association(
                    a,
                    b,
                    method=str(cfg.get("method", "spearman")),
                    alpha=cfg.get("alpha", 0.05),
                    min_n=cfg.get("min_n", 3),
                    threshold=cfg.get("threshold"),
                    ci_method=cfg.get("ci_method"),
                    n_bootstrap=cfg.get("n_bootstrap", 2000),
                    seed=int(cfg.get("seed", 0)),
                )
            elif kind == "distributional":
                proc = str(cfg.get("procedure", "ci_within_margin"))
                if "delta" not in cfg:
                    raise ValueError("distributional requires 'delta' in params")
                if proc == "ci_within_margin":
                    per_array[name] = self.compare_ci_within_margin(
                        a,
                        b,
                        delta=cfg["delta"],
                        alpha=cfg.get("alpha", 0.05),
                        n_bootstrap=cfg.get("n_bootstrap", 2000),
                        seed=int(cfg.get("seed", 0)),
                    )
                elif proc == "tost":
                    per_array[name] = self.compare_tost(
                        a,
                        b,
                        delta=cfg["delta"],
                        alpha=cfg.get("alpha", 0.05),
                    )
                else:
                    raise ValueError("Unsupported distributional procedure {!r}".format(proc))
            else:
                raise ValueError("Unsupported comparison kind {!r}".format(kind))

        out: Dict[str, Any] = {
            "kind": kind,
            "names_mismatch": False,
            "arrays": per_array,
        }
        if kind == "bitwise":
            out["all_equal"] = bool(per_array) and all(v["equal"] for v in per_array.values())
            out["any_degenerate"] = any(v["degenerate"] for v in per_array.values())
        elif kind == "within_tolerance":
            out["all_within_tolerance"] = bool(per_array) and all(
                v["within_tolerance"] for v in per_array.values()
            )
            out["any_degenerate"] = any(v["degenerate"] for v in per_array.values())
            abs_vals = [v["max_abs_diff"] for v in per_array.values() if v["max_abs_diff"] is not None]
            rel_vals = [v["max_rel_diff"] for v in per_array.values() if v["max_rel_diff"] is not None]
            out["max_abs_diff"] = max(abs_vals) if abs_vals else None
            out["max_rel_diff"] = max(rel_vals) if rel_vals else None
        return out

    @staticmethod
    def _decode_payloads(
        np: Any, payloads: Sequence[ArrayPayload], side: str
    ) -> Dict[str, Any]:
        decoded: Dict[str, Any] = {}
        for item in payloads:
            if not isinstance(item, ArrayPayload):
                raise TypeError(
                    "{} payloads must be ArrayPayload instances, got {}".format(
                        side, type(item).__name__
                    )
                )
            if item.name in decoded:
                raise ValueError("Duplicate array name {!r} on {} side".format(item.name, side))
            expected_shape = (
                tuple(int(d) for d in item.shape) if item.shape is not None else None
            )
            if item.npy_bytes.startswith(b"PK"):
                if item.dtype is not None and item.dtype != _STRING_DTYPE:
                    raise ValueError(
                        "NPZ payload for {} array {!r} is only supported for str.utf8, got dtype={!r}".format(
                            side, item.name, item.dtype
                        )
                    )
                str_arr = decode_string_npz_payload(
                    item.npy_bytes, name=item.name, shape=expected_shape
                )
                actual_digest = str_arr.canonical_digest()
                if actual_digest != item.canonical_digest:
                    raise ValueError(
                        "canonical_digest mismatch for {} array {!r}: expected {}, got {}".format(
                            side, item.name, item.canonical_digest, actual_digest
                        )
                    )
                decoded[item.name] = str_arr
                continue

            if item.dtype == _STRING_DTYPE and not item.npy_bytes.startswith(b"\x93NUMPY"):
                if expected_shape is None:
                    raise ValueError(
                        "str.utf8 payload for {} array {!r} requires shape when not wrapped in .npy/.npz".format(
                            side, item.name
                        )
                    )
                str_arr = StringArray.from_payload_bytes(item.npy_bytes, shape=expected_shape)
                actual_digest = str_arr.canonical_digest()
                if actual_digest != item.canonical_digest:
                    raise ValueError(
                        "canonical_digest mismatch for {} array {!r}: expected {}, got {}".format(
                            side, item.name, item.canonical_digest, actual_digest
                        )
                    )
                decoded[item.name] = str_arr
                continue

            norm_dtype, npy_shape, payload_bytes = decode_npy_raw(item.npy_bytes)
            actual_digest = canonical_array_digest(norm_dtype, npy_shape, payload_bytes)
            if actual_digest != item.canonical_digest:
                raise ValueError(
                    "canonical_digest mismatch for {} array {!r}: expected {}, got {}".format(
                        side, item.name, item.canonical_digest, actual_digest
                    )
                )
            if item.dtype is not None and item.dtype != norm_dtype:
                raise ValueError(
                    "dtype mismatch for {} array {!r}: expected {!r}, got {!r}".format(
                        side, item.name, item.dtype, norm_dtype
                    )
                )
            if expected_shape is not None and expected_shape != npy_shape:
                raise ValueError(
                    "shape mismatch for {} array {!r}: expected {}, got {}".format(
                        side, item.name, expected_shape, npy_shape
                    )
                )
            if norm_dtype == _STRING_DTYPE:
                decoded[item.name] = StringArray.from_payload_bytes(payload_bytes, shape=npy_shape)
            else:
                decoded[item.name] = np.load(io.BytesIO(item.npy_bytes), allow_pickle=False)
        return decoded


def get_numpy_backend() -> NumPyComparisonBackend:
    """Return a :class:`NumPyComparisonBackend`, raising if ``numpy`` is absent."""
    _require_numpy()
    return NumPyComparisonBackend()


def get_backend_identity() -> Dict[str, str]:
    """Return comparison-backend identity metadata for ``cisternal-core``."""
    return get_numpy_backend().backend_identity()
