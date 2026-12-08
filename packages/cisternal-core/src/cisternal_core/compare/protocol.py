"""Comparison-backend protocol (§8.2 contract 7) and stdlib `.npy` digest helpers.

This module is strictly Python 3.9+ stdlib-only. Backends return raw statistics only
and must never decide ``achieved_kinds`` or cell verdicts.
"""

from __future__ import annotations

import ast
import hashlib
import json
import struct
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable

FORBIDDEN_BACKEND_KEYS: FrozenSet[str] = frozenset({"achieved_kinds"})

_NPY_MAGIC = b"\x93NUMPY"
_DTYPE_ITEMSIZE: Dict[str, int] = {
    "|b1": 1,
    "|u1": 1,
    "|i1": 1,
    "<u2": 2,
    "<i2": 2,
    "<u4": 4,
    "<i4": 4,
    "<u8": 8,
    "<i8": 8,
    "<f2": 2,
    "<f4": 4,
    "<f8": 8,
    "<c8": 8,
    "<c16": 16,
}
_BIG_TO_LITTLE: Dict[str, str] = {
    ">u2": "<u2",
    ">i2": "<i2",
    ">u4": "<u4",
    ">i4": "<i4",
    ">u8": "<u8",
    ">i8": "<i8",
    ">f2": "<f2",
    ">f4": "<f4",
    ">f8": "<f8",
    ">c8": "<c8",
    ">c16": "<c16",
}
_ONE_BYTE_ALIASES: Dict[str, str] = {
    "<b1": "|b1",
    "=b1": "|b1",
    ">b1": "|b1",
    "<u1": "|u1",
    "=u1": "|u1",
    ">u1": "|u1",
    "<i1": "|i1",
    "=i1": "|i1",
    ">i1": "|i1",
}


class MissingOptionalDependencyError(ImportError):
    """Raised when an optional comparison extra (``numpy`` or ``stats``) is not installed."""


class ComparisonProtocolError(ValueError):
    """Raised when a comparison backend violates §8.2 contract 7 (e.g. returns ``achieved_kinds``)."""


@dataclass(frozen=True)
class ArrayPayload:
    """Named array payload passed to a :class:`ComparisonBackend`."""

    name: str
    canonical_digest: str
    npy_bytes: bytes


@runtime_checkable
class ComparisonBackend(Protocol):
    """Protocol for pluggable array-comparison backends (§8.2 contract 7)."""

    def backend_identity(self) -> Dict[str, str]:
        """Return distribution, version, name, and file sha256 metadata for pinning."""
        ...

    def compare_cell(
        self,
        ours: Sequence[ArrayPayload],
        ref: Sequence[ArrayPayload],
        *,
        kind: str,
        params: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Compare named arrays for a cell and return raw statistics only (never ``achieved_kinds``)."""
        ...


def _contains_forbidden_key(obj: Any) -> Optional[str]:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if k in FORBIDDEN_BACKEND_KEYS:
                return str(k)
            found = _contains_forbidden_key(v)
            if found is not None:
                return found
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found = _contains_forbidden_key(item)
            if found is not None:
                return found
    return None


def validate_backend_result(result: Any) -> Dict[str, Any]:
    """Validate that a comparison backend returned raw statistics only (no ``achieved_kinds``)."""
    if not isinstance(result, Mapping):
        raise ComparisonProtocolError(
            "Comparison backend must return a mapping, got {}".format(type(result).__name__)
        )
    forbidden = _contains_forbidden_key(result)
    if forbidden is not None:
        raise ComparisonProtocolError(
            "Comparison backends must return raw statistics only and must not return {!r}".format(
                forbidden
            )
        )
    return dict(result)


def run_backend_comparison(
    backend: ComparisonBackend,
    ours: Sequence[ArrayPayload],
    ref: Sequence[ArrayPayload],
    *,
    kind: str,
    params: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute ``backend.compare_cell`` and enforce §8.2 contract 7 on the returned mapping."""
    if not isinstance(backend, ComparisonBackend):
        raise ComparisonProtocolError(
            "Object {} does not implement ComparisonBackend".format(type(backend).__name__)
        )
    raw = backend.compare_cell(ours, ref, kind=kind, params=params)
    return validate_backend_result(raw)


def _normalize_npy_dtype(descr: str) -> str:
    if descr in _DTYPE_ITEMSIZE:
        return descr
    if descr in _BIG_TO_LITTLE:
        return _BIG_TO_LITTLE[descr]
    if descr in _ONE_BYTE_ALIASES:
        return _ONE_BYTE_ALIASES[descr]
    if descr.startswith("="):
        candidate = "<" + descr[1:]
        if candidate in _DTYPE_ITEMSIZE:
            return candidate
    raise ValueError("Unsupported .npy dtype descriptor: {!r}".format(descr))


def _swap_endianness(data: bytes, itemsize: int) -> bytes:
    if itemsize <= 1:
        return data
    out = bytearray(len(data))
    for i in range(0, len(data), itemsize):
        out[i : i + itemsize] = data[i : i + itemsize][::-1]
    return bytes(out)


def decode_npy_raw(data: bytes) -> Tuple[str, Tuple[int, ...], bytes]:
    """Decode a `.npy` byte stream into ``(le_dtype_str, shape, le_c_bytes)`` without NumPy."""
    if not data.startswith(_NPY_MAGIC) or len(data) < 10:
        raise ValueError("Invalid .npy header: missing NUMPY magic")
    major, _minor = struct.unpack("<BB", data[6:8])
    if major == 1:
        (hdr_len,) = struct.unpack("<H", data[8:10])
        hdr_start = 10
    elif major in (2, 3):
        if len(data) < 12:
            raise ValueError("Truncated .npy v2/v3 header")
        (hdr_len,) = struct.unpack("<I", data[8:12])
        hdr_start = 12
    else:
        raise ValueError("Unsupported .npy format version: {}".format(major))
    hdr_end = hdr_start + hdr_len
    if len(data) < hdr_end:
        raise ValueError("Truncated .npy header bytes")
    encoding = "utf-8" if major == 3 else "latin1"
    header = ast.literal_eval(data[hdr_start:hdr_end].decode(encoding).strip())
    if not isinstance(header, dict):
        raise ValueError("Malformed .npy header dictionary")
    if header.get("fortran_order"):
        raise ValueError("Fortran-ordered .npy arrays are not supported")
    raw_descr = str(header["descr"])
    norm_dtype = _normalize_npy_dtype(raw_descr)
    shape = tuple(int(d) for d in header["shape"])
    itemsize = _DTYPE_ITEMSIZE[norm_dtype]
    expected_len = itemsize
    for dim in shape:
        if dim < 0:
            raise ValueError("Negative dimension in .npy shape: {}".format(shape))
        expected_len *= dim
    payload = data[hdr_end:]
    if len(payload) != expected_len:
        raise ValueError(
            ".npy payload length {} does not match shape {} and dtype {} (expected {})".format(
                len(payload), shape, norm_dtype, expected_len
            )
        )
    if raw_descr.startswith(">"):
        if norm_dtype in ("<c8", "<c16"):
            half = itemsize // 2
            payload = _swap_endianness(payload, half)
        else:
            payload = _swap_endianness(payload, itemsize)
    return norm_dtype, shape, payload


def canonical_array_digest_from_npy(npy_bytes: bytes) -> str:
    """Compute canonical SHA-256 over ``(le_dtype_str, canonical JSON shape, LE C bytes)``."""
    norm_dtype, shape, payload = decode_npy_raw(npy_bytes)
    shape_bytes = json.dumps(list(shape), separators=(",", ":")).encode("utf-8")
    h = hashlib.sha256()
    h.update(norm_dtype.encode("utf-8"))
    h.update(b"\x00")
    h.update(shape_bytes)
    h.update(b"\x00")
    h.update(payload)
    return h.hexdigest()


__all__ = [
    "ArrayPayload",
    "ComparisonBackend",
    "ComparisonProtocolError",
    "FORBIDDEN_BACKEND_KEYS",
    "MissingOptionalDependencyError",
    "canonical_array_digest_from_npy",
    "decode_npy_raw",
    "run_backend_comparison",
    "validate_backend_result",
]
