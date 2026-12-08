"""Contract 7 protocol tests: raw stats only, achieved_kinds rejection, optional dependency errors."""

from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pytest

from cisternal_core.compare import (
    STRING_DTYPE,
    ArrayPayload,
    ComparisonBackend,
    ComparisonProtocolError,
    StringArray,
    canonical_array_digest_from_npy,
    encode_string_npz,
    get_backend_identity,
    get_numpy_backend,
    run_backend_comparison,
    validate_backend_result,
)

SRC_DIR = Path(__file__).resolve().parents[1] / "src"


def _make_payload(name: str, arr: np.ndarray) -> ArrayPayload:
    buf = io.BytesIO()
    np.save(buf, arr, allow_pickle=False)
    npy_bytes = buf.getvalue()
    return ArrayPayload(
        name=name,
        canonical_digest=canonical_array_digest_from_npy(npy_bytes),
        npy_bytes=npy_bytes,
    )


def test_numpy_backend_implements_protocol_and_returns_no_achieved_kinds() -> None:
    backend = get_numpy_backend()
    assert isinstance(backend, ComparisonBackend)
    ident = backend.backend_identity()
    assert ident["name"] == "numpy"
    assert ident["distribution"] == "cisternal-core"
    assert len(ident["file_sha256"]) == 64

    a = _make_payload("scores", np.array([1.0, 2.0, 3.0], dtype=np.float32))
    b = _make_payload("scores", np.array([1.0, 2.0, 3.0], dtype=np.float32))
    res = run_backend_comparison(backend, [a], [b], kind="bitwise")
    assert "achieved_kinds" not in res
    assert res["all_equal"] is True


def test_nc_backend_returning_achieved_kinds_is_rejected() -> None:
    class BadBackend:
        def backend_identity(self) -> dict[str, str]:
            return {"name": "bad", "distribution": "test", "version": "0.1.0", "file_sha256": "0" * 64}

        def compare_cell(
            self,
            ours: Sequence[ArrayPayload],
            ref: Sequence[ArrayPayload],
            *,
            kind: str,
            params: Mapping[str, Any] | None = None,
        ) -> dict[str, Any]:
            return {"all_equal": True, "achieved_kinds": ["bitwise"]}

    a = _make_payload("x", np.array([1.0], dtype=np.float32))
    with pytest.raises(ComparisonProtocolError, match="achieved_kinds"):
        run_backend_comparison(BadBackend(), [a], [a], kind="bitwise")

    # Nested achieved_kinds anywhere in result must also fail
    with pytest.raises(ComparisonProtocolError, match="achieved_kinds"):
        validate_backend_result({"arrays": {"x": {"achieved_kinds": ["bitwise"]}}})


def test_nc_tampered_array_payload_digest_is_refused() -> None:
    backend = get_numpy_backend()
    a = _make_payload("scores", np.array([1.0, 2.0], dtype=np.float32))
    tampered = ArrayPayload(name="scores", canonical_digest="0" * 64, npy_bytes=a.npy_bytes)
    with pytest.raises(ValueError, match="canonical_digest"):
        run_backend_comparison(backend, [tampered], [a], kind="bitwise")


def test_nc_missing_numpy_raises_error_naming_extra() -> None:
    code = """
import sys
sys.path.insert(0, sys.argv[1])
import cisternal_core.compare as cmp
try:
    cmp.get_numpy_backend()
except cmp.MissingOptionalDependencyError as exc:
    assert isinstance(exc, ImportError)
    assert "cisternal-core[numpy]" in str(exc), str(exc)
    print("ok")
else:
    raise AssertionError("Expected MissingOptionalDependencyError")
"""
    base_py = os.path.realpath(sys.executable)
    proc = subprocess.run([base_py, "-I", "-c", code, str(SRC_DIR)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


def test_nc_missing_scipy_raises_error_naming_extra() -> None:
    code = f"""
import importlib.abc
import sys
sys.path.insert(0, {str(SRC_DIR)!r})

class BlockScipy(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "scipy" or fullname.startswith("scipy."):
            raise ModuleNotFoundError("No module named 'scipy'")
        return None

sys.meta_path.insert(0, BlockScipy())
import numpy as np
from cisternal_core import compare

try:
    compare.compare_tost(np.array([1.0, 2.0, 3.0]), np.array([1.0, 2.0, 3.0]), delta=0.5)
except compare.MissingOptionalDependencyError as exc:
    assert isinstance(exc, ImportError)
    assert "cisternal-core[stats]" in str(exc), str(exc)
    print("ok")
else:
    raise AssertionError("Expected MissingOptionalDependencyError")
"""
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


def test_get_backend_identity_matches_backend_instance() -> None:
    ident = get_backend_identity()
    backend_ident = get_numpy_backend().backend_identity()
    assert ident == backend_ident
    assert ident["distribution"] == "cisternal-core"
    assert ident["name"] == "numpy"
    assert isinstance(ident["version"], str) and ident["version"]
    assert len(ident["file_sha256"]) == 64


def test_string_array_canonical_digest_and_npz_roundtrip() -> None:
    sa_2d = StringArray.from_sequence([["ALA", "GLY"], ["", "SER"]])
    assert sa_2d.dtype == STRING_DTYPE
    assert sa_2d.shape == (2, 2)
    assert sa_2d.size == 4
    npz_bytes = encode_string_npz("resnames", sa_2d)
    payload = ArrayPayload(
        name="resnames",
        canonical_digest=sa_2d.canonical_digest(),
        npy_bytes=npz_bytes,
        dtype=STRING_DTYPE,
        shape=sa_2d.shape,
    )
    res = run_backend_comparison(get_numpy_backend(), [payload], [payload], kind="bitwise")
    assert res["all_equal"] is True
    assert res["arrays"]["resnames"]["dtype_ours"] == STRING_DTYPE
    assert res["arrays"]["resnames"]["shape_ours"] == [2, 2]
