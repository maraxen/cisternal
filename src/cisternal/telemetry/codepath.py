"""Codepath & closed-domain argument-shape telemetry helpers (FR-5, CH-6).

Provides:
- ``codepath(...)``: lightweight regime marker emitting ``codepath.hit``.
- ``compute_arg_shape(...)``: closed-domain summary (presence, nullity, bool
  flags, declared enum buckets, and deterministic presence bitmask) with zero
  raw string values, paths, URLs, or secrets (CH-6).
- ``emit_tool_shape(...)``: lightweight emitter for ``mcp.tool_shape``.

All emitters follow the never-raise telemetry contract (C4/C5), return ``False``
when the global pipeline is uninitialized (``get_pipeline() is None``), and
use ``emit_event`` so ``_build_record()`` snapshots ContextVars on the producer
thread (CH-4) without ``os.fork()`` (C9).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
import hashlib
from typing import Any

from cisternal.telemetry.pipeline import get_pipeline

_PRESENCE_MASK_BITS = 52


def _presence_bitmask(present_keys: list[str]) -> int:
    """Compute a deterministic compact 52-bit presence mask over key names only."""
    mask = 0
    for key in present_keys:
        digest = hashlib.blake2s(key.encode("utf-8"), digest_size=8).digest()
        word0 = int.from_bytes(digest[:4], "big")
        word1 = int.from_bytes(digest[4:], "big")
        mask |= 1 << (word0 % _PRESENCE_MASK_BITS)
        mask |= 1 << (word1 % _PRESENCE_MASK_BITS)
    return mask


def compute_arg_shape(
    arguments: Mapping[str, Any] | None,
    *,
    enum_params: Mapping[str, Collection[str]] | None = None,
) -> dict[str, Any]:
    """Build a closed-domain argument-shape summary without raw values (CH-6).

    Returns a dictionary containing ONLY:
    - ``present_keys``: sorted list of keys whose value is not ``None``.
    - ``null_keys``: sorted list of keys whose value is ``None``.
    - ``bool_flags``: sorted ``{key: bool}`` for boolean-valued arguments.
    - ``enum_buckets``: sorted ``{key: bucket}`` ONLY for keys declared in
      ``enum_params`` with a non-``None`` value; maps ``str(val)`` if it belongs
      to the allowed enum set, otherwise ``"__other__"``.
    - ``presence_mask``: compact deterministic integer bitmask derived solely
      from ``present_keys``.
    """
    if not isinstance(arguments, Mapping) or not arguments:
        return {
            "present_keys": [],
            "null_keys": [],
            "bool_flags": {},
            "enum_buckets": {},
            "presence_mask": 0,
        }

    present_keys: list[str] = []
    null_keys: list[str] = []
    bool_flags: dict[str, bool] = {}
    enum_buckets: dict[str, str] = {}

    normalized_enums: dict[str, frozenset[str]] = {}
    if isinstance(enum_params, Mapping):
        for param, allowed in enum_params.items():
            normalized_enums[str(param)] = frozenset(str(item) for item in allowed)

    for raw_key in sorted(arguments.keys(), key=lambda k: str(k)):
        key = str(raw_key)
        val = arguments[raw_key]
        if val is None:
            null_keys.append(key)
            continue

        present_keys.append(key)
        if isinstance(val, bool):
            bool_flags[key] = val
        if key in normalized_enums:
            allowed_values = normalized_enums[key]
            try:
                candidate = str(val)
                enum_buckets[key] = candidate if candidate in allowed_values else "__other__"
            except Exception:
                enum_buckets[key] = "__other__"

    return {
        "present_keys": present_keys,
        "null_keys": null_keys,
        "bool_flags": bool_flags,
        "enum_buckets": enum_buckets,
        "presence_mask": _presence_bitmask(present_keys),
    }


def codepath(
    codepath_id: str,
    *,
    regime: str | None = None,
    guard_class: str | None = None,
    provenance: str | None = None,
    **extra: Any,
) -> bool:
    """Emit a ``codepath.hit`` telemetry record if the pipeline is initialized.

    Never raises. Returns ``False`` when ``get_pipeline() is None``.
    """
    try:
        if get_pipeline() is None:
            return False

        import cisternal

        fields: dict[str, Any] = {"codepath_id": codepath_id, **extra}
        if regime is not None:
            fields["regime"] = regime
        if guard_class is not None:
            fields["guard_class"] = guard_class
        if provenance is not None:
            fields["provenance"] = provenance
        cisternal.emit_event("codepath.hit", **fields)
        return True
    except Exception:
        return False


def emit_tool_shape(
    tool_name: str,
    arg_shape: dict[str, Any],
    request_id: str,
    *,
    provenance: str | None = None,
) -> bool:
    """Emit a ``mcp.tool_shape`` telemetry record if the pipeline is initialized.

    Never raises. Returns ``False`` when ``get_pipeline() is None``.
    """
    try:
        if get_pipeline() is None:
            return False

        import cisternal

        fields: dict[str, Any] = {
            "tool": tool_name,
            "arg_shape": arg_shape,
            "request_id": request_id,
        }
        if provenance is not None:
            fields["provenance"] = provenance
        cisternal.emit_event("mcp.tool_shape", **fields)
        return True
    except Exception:
        return False


__all__ = [
    "codepath",
    "compute_arg_shape",
    "emit_tool_shape",
]
