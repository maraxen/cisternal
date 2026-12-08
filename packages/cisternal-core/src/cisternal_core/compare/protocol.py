"""Comparison-backend protocol (§8.2 contract 7) and stdlib `.npy` digest helpers.

This module is strictly Python 3.9+ stdlib-only. Backends return raw statistics only
and must never decide ``achieved_kinds`` or cell verdicts.
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import math
import struct
import zipfile
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable

FORBIDDEN_BACKEND_KEYS: FrozenSet[str] = frozenset({"achieved_kinds"})
STRING_DTYPE = "str.utf8"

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
    dtype: Optional[str] = None
    shape: Optional[Tuple[int, ...]] = None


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


def _validate_shape(shape: Sequence[int], label: str = "shape") -> Tuple[int, ...]:
    if isinstance(shape, (str, bytes)) or not isinstance(shape, Sequence):
        raise ValueError("Invalid {}: {!r}".format(label, shape))
    dims = []
    for dim in shape:
        if isinstance(dim, bool) or not isinstance(dim, int) or dim < 0:
            raise ValueError("Invalid dimension in {} {!r}: {!r}".format(label, shape, dim))
        dims.append(dim)
    return tuple(dims)


def _flatten_str_sequence(obj: Any) -> Tuple[Tuple[int, ...], Tuple[Any, ...]]:
    if not isinstance(obj, (list, tuple)):
        return (), (obj,)
    if not obj:
        return (0,), ()
    first_shape, _ = _flatten_str_sequence(obj[0])
    flat = []
    for item in obj:
        sub_shape, sub_flat = _flatten_str_sequence(item)
        if sub_shape != first_shape:
            raise ValueError(
                "Ragged nested sequence: expected subshape {}, got {}".format(
                    first_shape, sub_shape
                )
            )
        flat.extend(sub_flat)
    return (len(obj),) + first_shape, tuple(flat)


def _validate_string_element(val: Any) -> bytes:
    if not isinstance(val, str):
        raise ValueError("StringArray elements must be str, got {}".format(type(val).__name__))
    if "\x00" in val:
        raise ValueError("StringArray elements must not contain U+0000 (NUL)")
    try:
        return val.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError(
            "Invalid UTF-8 / lone surrogate in StringArray element: {}".format(exc)
        ) from exc


def _coerce_raw_part(obj: Any) -> Tuple[str, Tuple[int, ...], bytes]:
    if isinstance(obj, tuple) and len(obj) == 3:
        raw_descr = str(obj[0])
        norm_dtype = _normalize_npy_dtype(raw_descr)
        shape = _validate_shape(obj[1], "part shape")
        data = bytes(obj[2])
    else:
        dtype_obj = getattr(obj, "dtype", None)
        shape_obj = getattr(obj, "shape", None)
        tobytes_fn = getattr(obj, "tobytes", None)
        data_attr = getattr(obj, "data", None)
        if dtype_obj is None or shape_obj is None or (not callable(tobytes_fn) and data_attr is None):
            raise TypeError(
                "Expected (dtype, shape, bytes) or array-like part, got {}".format(
                    type(obj).__name__
                )
            )
        raw_descr = str(getattr(dtype_obj, "str", None) or dtype_obj)
        norm_dtype = _normalize_npy_dtype(raw_descr)
        shape = _validate_shape(tuple(int(d) for d in shape_obj), "part shape")
        if callable(tobytes_fn):
            try:
                data = bytes(tobytes_fn("C"))
            except TypeError:
                data = bytes(tobytes_fn())
        elif data_attr is not None:
            data = bytes(data_attr)
        else:
            raise TypeError(
                "Expected (dtype, shape, bytes) or array-like part, got {}".format(
                    type(obj).__name__
                )
            )
        if raw_descr.startswith(">"):
            data = _swap_endianness(data, _DTYPE_ITEMSIZE[norm_dtype])

    expected_len = _DTYPE_ITEMSIZE[norm_dtype] * math.prod(shape)
    if len(data) != expected_len:
        raise ValueError(
            "Part byte length {} does not match shape {} and dtype {} (expected {})".format(
                len(data), shape, norm_dtype, expected_len
            )
        )
    return norm_dtype, shape, data


@dataclass(frozen=True)
class StringArray:
    """Pure-stdlib UTF-8 string array (``str.utf8``) with canonical offset+byte encoding."""

    shape: Tuple[int, ...]
    values: Tuple[str, ...]

    def __post_init__(self) -> None:
        shape_t = _validate_shape(self.shape, "StringArray shape")
        object.__setattr__(self, "shape", shape_t)
        if isinstance(self.values, (str, bytes)) or not isinstance(self.values, Sequence):
            raise ValueError("StringArray values must be a sequence of str")
        expected_n = math.prod(shape_t)
        if len(self.values) != expected_n:
            raise ValueError(
                "StringArray length {} does not match shape {} (expected {})".format(
                    len(self.values), shape_t, expected_n
                )
            )
        validated = []
        for item in self.values:
            _validate_string_element(item)
            validated.append(item)
        object.__setattr__(self, "values", tuple(validated))

    @property
    def dtype(self) -> str:
        return STRING_DTYPE

    @property
    def size(self) -> int:
        return len(self.values)

    @classmethod
    def from_sequence(cls, values: Any) -> StringArray:
        """Build a :class:`StringArray` from nested Python sequences (or scalar str) without normalization."""
        shape, flat = _flatten_str_sequence(values)
        return cls(shape=shape, values=flat)

    def encode_parts(
        self,
    ) -> Tuple[Tuple[str, Tuple[int, ...], bytes], Tuple[str, Tuple[int, ...], bytes]]:
        """Return ``(offsets_i8, utf8_u1)`` ``(dtype, shape, bytes)`` parts per WP59 D7."""
        offsets = [0]
        chunks = []
        total = 0
        for item in self.values:
            encoded = _validate_string_element(item)
            total += len(encoded)
            offsets.append(total)
            chunks.append(encoded)
        offsets_bytes = struct.pack("<{}q".format(len(offsets)), *offsets)
        utf8_bytes = b"".join(chunks)
        return (
            ("<i8", (len(offsets),), offsets_bytes),
            ("|u1", (len(utf8_bytes),), utf8_bytes),
        )

    def payload_bytes(self) -> bytes:
        """Return canonical payload: ``(n + 1)`` LE ``int64`` offsets followed by UTF-8 bytes."""
        off_part, utf_part = self.encode_parts()
        return off_part[2] + utf_part[2]

    def canonical_digest(self) -> str:
        """Return canonical SHA-256 digest for ``str.utf8``."""
        return canonical_array_digest(STRING_DTYPE, self.shape, self.payload_bytes())

    @classmethod
    def from_parts(
        cls,
        offsets: Any,
        utf8: Any,
        *,
        shape: Optional[Sequence[int]] = None,
    ) -> StringArray:
        """Decode and validate a :class:`StringArray` from ``<key>.offsets`` and ``<key>.utf8``."""
        off_dt, off_sh, off_data = _coerce_raw_part(offsets)
        utf_dt, utf_sh, utf_data = _coerce_raw_part(utf8)
        if off_dt != "<i8" or len(off_sh) != 1 or off_sh[0] < 1:
            raise ValueError(
                "StringArray offsets must be 1D <i8 with length >= 1, got dtype={!r} shape={}".format(
                    off_dt, off_sh
                )
            )
        if utf_dt != "|u1" or len(utf_sh) != 1:
            raise ValueError(
                "StringArray utf8 payload must be 1D |u1, got dtype={!r} shape={}".format(
                    utf_dt, utf_sh
                )
            )
        n_offsets = off_sh[0]
        n = n_offsets - 1
        offset_vals = struct.unpack("<{}q".format(n_offsets), off_data)
        if offset_vals[0] != 0:
            raise ValueError("StringArray offsets[0] must be 0, got {}".format(offset_vals[0]))
        for idx in range(n):
            if offset_vals[idx + 1] < offset_vals[idx]:
                raise ValueError(
                    "StringArray offsets must be monotonic non-decreasing at index {}: {} > {}".format(
                        idx, offset_vals[idx], offset_vals[idx + 1]
                    )
                )
        if offset_vals[-1] != len(utf_data):
            raise ValueError(
                "StringArray offsets[-1] ({}) != utf8 byte length ({})".format(
                    offset_vals[-1], len(utf_data)
                )
            )
        if shape is None:
            resolved_shape: Tuple[int, ...] = (n,)
        else:
            resolved_shape = _validate_shape(shape, "StringArray shape")
            if math.prod(resolved_shape) != n:
                raise ValueError(
                    "StringArray shape {} product {} != element count {}".format(
                        resolved_shape, math.prod(resolved_shape), n
                    )
                )
        decoded = []
        for idx in range(n):
            chunk = utf_data[offset_vals[idx] : offset_vals[idx + 1]]
            if b"\x00" in chunk:
                raise ValueError("StringArray element {} contains NUL byte (U+0000)".format(idx))
            try:
                decoded.append(chunk.decode("utf-8", errors="strict"))
            except UnicodeDecodeError as exc:
                raise ValueError(
                    "Invalid UTF-8 in StringArray element {}: {}".format(idx, exc)
                ) from exc
        return cls(shape=resolved_shape, values=tuple(decoded))

    @classmethod
    def from_payload_bytes(cls, payload: bytes, *, shape: Sequence[int]) -> StringArray:
        """Decode and validate a :class:`StringArray` from canonical ``payload_bytes``."""
        resolved_shape = _validate_shape(shape, "StringArray shape")
        n = math.prod(resolved_shape)
        off_len = (n + 1) * 8
        if len(payload) < off_len:
            raise ValueError(
                "str.utf8 payload length {} is shorter than {} offsets bytes for shape {}".format(
                    len(payload), off_len, resolved_shape
                )
            )
        off_bytes = payload[:off_len]
        utf_bytes = payload[off_len:]
        return cls.from_parts(
            ("<i8", (n + 1,), off_bytes),
            ("|u1", (len(utf_bytes),), utf_bytes),
            shape=resolved_shape,
        )


def _encode_npy_part(dtype_str: str, shape: Tuple[int, ...], data: bytes) -> bytes:
    header_dict = "{{'descr': {!r}, 'fortran_order': False, 'shape': {!r}, }}".format(
        dtype_str, shape
    )
    header_bytes = header_dict.encode("latin1") + b"\n"
    pad_v1 = (-(10 + len(header_bytes))) % 64
    if len(header_bytes) + pad_v1 <= 65535:
        padded_hdr = header_bytes[:-1] + (b" " * pad_v1) + b"\n"
        return _NPY_MAGIC + struct.pack("<BBH", 1, 0, len(padded_hdr)) + padded_hdr + data
    pad_v2 = (-(12 + len(header_bytes))) % 64
    padded_hdr = header_bytes[:-1] + (b" " * pad_v2) + b"\n"
    return _NPY_MAGIC + struct.pack("<BBI", 2, 0, len(padded_hdr)) + padded_hdr + data


def encode_string_npz(name: str, array: StringArray) -> bytes:
    """Encode a :class:`StringArray` into a deterministic 2-member ``.npz`` without NumPy."""
    if not isinstance(array, StringArray):
        raise TypeError("encode_string_npz requires a StringArray, got {}".format(type(array).__name__))
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Array name must be a non-empty string, got {!r}".format(name))
    base = name[:-4] if name.endswith(".npy") else name
    if not base or "\x00" in base or "\\" in base or base.startswith("/") or ".." in base.split("/"):
        raise ValueError("Array name contains forbidden path characters: {!r}".format(name))
    if base.endswith(".offsets") or base.endswith(".utf8"):
        raise ValueError("str.utf8 array key {!r} must not end with '.offsets' or '.utf8'".format(name))

    off_part, utf_part = array.encode_parts()
    members = {
        "{}.offsets.npy".format(base): _encode_npy_part(*off_part),
        "{}.utf8.npy".format(base): _encode_npy_part(*utf_part),
    }
    buf = io.BytesIO()
    fixed_dt = (2026, 1, 1, 0, 0, 0)
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for member_name in sorted(members):
            zi = zipfile.ZipInfo(filename=member_name, date_time=fixed_dt)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, members[member_name])
    return buf.getvalue()


def decode_string_npz_payload(
    npz_bytes: bytes,
    *,
    name: Optional[str] = None,
    shape: Optional[Sequence[int]] = None,
) -> StringArray:
    """Decode a WP59 2-member ``.npz`` payload into a validated :class:`StringArray`."""
    raw_members: Dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(npz_bytes), mode="r") as zf:
        for info in zf.infolist():
            mname = info.filename
            if mname in raw_members:
                raise ValueError("Duplicate ZIP member name in .npz archive: {!r}".format(mname))
            raw_members[mname] = zf.read(info)
    if len(raw_members) != 2:
        raise ValueError(
            "str.utf8 .npz payload must contain exactly 2 members (.offsets.npy and .utf8.npy), "
            "got {}".format(sorted(raw_members))
        )

    off_key: Optional[str] = None
    utf_key: Optional[str] = None
    for mname in sorted(raw_members):
        if mname.endswith(".offsets.npy"):
            off_key = mname
        elif mname.endswith(".utf8.npy"):
            utf_key = mname
        elif mname == "offsets.npy":
            off_key = mname
        elif mname == "utf8.npy":
            utf_key = mname
        else:
            raise ValueError("Unexpected member {!r} in str.utf8 .npz payload".format(mname))

    if off_key is None or utf_key is None:
        raise ValueError(
            "str.utf8 .npz payload missing .offsets.npy / .utf8.npy pair: {}".format(
                sorted(raw_members)
            )
        )

    if off_key == "offsets.npy" and utf_key == "utf8.npy":
        pass
    else:
        off_base = off_key[: -len(".offsets.npy")] if off_key.endswith(".offsets.npy") else ""
        utf_base = utf_key[: -len(".utf8.npy")] if utf_key.endswith(".utf8.npy") else ""
        if not off_base or off_base != utf_base:
            raise ValueError(
                "Mismatched str.utf8 .npz member pair: {!r} vs {!r}".format(off_key, utf_key)
            )
        if name is not None and off_base != name and not off_base.endswith("/" + name):
            raise ValueError(
                "str.utf8 .npz member prefix {!r} does not match payload name {!r}".format(
                    off_base, name
                )
            )

    off_part = decode_npy_raw(raw_members[off_key])
    utf_part = decode_npy_raw(raw_members[utf_key])
    return StringArray.from_parts(off_part, utf_part, shape=shape)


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
    shape = _validate_shape(tuple(int(d) for d in header["shape"]), ".npy shape")
    payload = data[hdr_end:]
    if raw_descr == STRING_DTYPE:
        StringArray.from_payload_bytes(payload, shape=shape)
        return STRING_DTYPE, shape, payload
    norm_dtype = _normalize_npy_dtype(raw_descr)
    itemsize = _DTYPE_ITEMSIZE[norm_dtype]
    expected_len = itemsize * math.prod(shape)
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


def canonical_array_digest(dtype_str: str, shape: Sequence[int], raw_le_c_bytes: bytes) -> str:
    """Compute canonical SHA-256 over ``(le_dtype_str, canonical JSON shape, LE C bytes)``."""
    norm_dtype = STRING_DTYPE if dtype_str == STRING_DTYPE else _normalize_npy_dtype(dtype_str)
    shape_list = [int(d) for d in _validate_shape(shape)]
    shape_bytes = json.dumps(shape_list, separators=(",", ":")).encode("utf-8")
    h = hashlib.sha256()
    h.update(norm_dtype.encode("utf-8"))
    h.update(b"\x00")
    h.update(shape_bytes)
    h.update(b"\x00")
    h.update(raw_le_c_bytes)
    return h.hexdigest()


def canonical_array_digest_from_npy(npy_bytes: bytes) -> str:
    """Compute canonical SHA-256 over ``(le_dtype_str, canonical JSON shape, LE C bytes)``."""
    norm_dtype, shape, payload = decode_npy_raw(npy_bytes)
    return canonical_array_digest(norm_dtype, shape, payload)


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
    "decode_npy_raw",
    "decode_string_npz_payload",
    "encode_string_npz",
    "run_backend_comparison",
    "validate_backend_result",
]
