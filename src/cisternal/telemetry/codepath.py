"""Codepath & closed-domain argument-shape telemetry helpers (FR-5, CH-6).

Provides:
- ``codepath(...)``: lightweight regime marker emitting ``codepath.hit``.
- ``compute_arg_shape(...)``: closed-domain summary (presence, nullity, bool
  flags, declared enum buckets, and deterministic presence bitmask) with zero
  raw string values, paths, URLs, or secrets (CH-6).
- ``emit_tool_shape(...)``: lightweight emitter for ``mcp.tool_shape``.
- ``emit_skill_opportunity(...)``: lightweight emitter for ``skill.opportunity``.

All emitters follow the never-raise telemetry contract (C4/C5), return ``False``
when the global pipeline is uninitialized (``get_pipeline() is None``), and
use ``emit_event`` so ``_build_record()`` snapshots ContextVars on the producer
thread (CH-4) without ``os.fork()`` (C9).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
import hashlib
import os
from pathlib import Path
import re
from typing import Any, Literal

from cisternal.telemetry.pipeline import get_pipeline

_PRESENCE_MASK_BITS = 52
_PARAM_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_VALID_SKILL_OPPORTUNITIES = frozenset({"hit", "miss"})


def _resolve_cwd(cwd: str | Path | None) -> str:
    """Resolve an explicit cwd path to str, falling back to os.getcwd()."""
    return str(cwd) if cwd is not None else os.getcwd()


def _coerce_param_names(params: Any) -> list[str] | None:
    """Validate and coerce closed-domain parameter names only (CH-6)."""
    if params is None or not isinstance(params, (list, tuple)):
        return None
    if len(params) == 0:
        return []
    cleaned: list[str] = []
    for item in params:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if not name or not _PARAM_NAME_RE.fullmatch(name):
            continue
        cleaned.append(str(name))
    return cleaned if cleaned else None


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
    cwd: str | Path | None = None,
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
        if cwd is not None:
            fields["cwd"] = str(cwd)
        else:
            fields.setdefault("cwd", os.getcwd())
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
    cwd: str | Path | None = None,
    parity_miss: bool | None = None,
    missing_params: list[str] | tuple[str, ...] | None = None,
    dropped_params: list[str] | tuple[str, ...] | None = None,
    excess_spend: float | int | None = None,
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
            "cwd": _resolve_cwd(cwd),
        }
        if provenance is not None:
            fields["provenance"] = provenance
        if parity_miss is not None:
            fields["parity_miss"] = bool(parity_miss)
        clean_missing = _coerce_param_names(missing_params)
        if clean_missing is not None:
            fields["missing_params"] = clean_missing
        clean_dropped = _coerce_param_names(dropped_params)
        if clean_dropped is not None:
            fields["dropped_params"] = clean_dropped
        if excess_spend is not None and not isinstance(excess_spend, bool):
            fields["excess_spend"] = float(excess_spend)
        cisternal.emit_event("mcp.tool_shape", **fields)
        return True
    except Exception:
        return False


def emit_skill_opportunity(
    skill: str,
    *,
    opportunity: Literal["hit", "miss"],
    tool: str | None = None,
    provenance: str | None = None,
    cwd: str | Path | None = None,
    excess_spend: float | int | None = None,
) -> bool:
    """Emit a ``skill.opportunity`` telemetry record if the pipeline is initialized.

    Validates ``skill`` (non-empty string) and ``opportunity`` (``"hit"`` or
    ``"miss"``) before checking the pipeline, raising ``ValueError`` on invalid
    inputs. Returns ``False`` when ``get_pipeline() is None`` or emission fails.
    """
    if not isinstance(skill, str) or not skill.strip():
        raise ValueError("skill must be a non-empty string")
    if opportunity not in _VALID_SKILL_OPPORTUNITIES:
        raise ValueError(
            f"opportunity must be 'hit' or 'miss', got {opportunity!r}"
        )

    try:
        if get_pipeline() is None:
            return False

        import cisternal

        fields: dict[str, Any] = {
            "skill": skill.strip(),
            "skill_opportunity": opportunity,
            "cwd": _resolve_cwd(cwd),
        }
        if tool is not None:
            fields["tool"] = tool
        if provenance is not None:
            fields["provenance"] = provenance
        if excess_spend is not None and not isinstance(excess_spend, bool):
            fields["excess_spend"] = float(excess_spend)
        cisternal.emit_event("skill.opportunity", **fields)
        return True
    except Exception:
        return False


__all__ = [
    "codepath",
    "compute_arg_shape",
    "emit_skill_opportunity",
    "emit_tool_shape",
]
