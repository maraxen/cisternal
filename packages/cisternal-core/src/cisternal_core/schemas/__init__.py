"""Published Bathos parity JSON Schemas (stdlib-only, Unix-only package)."""

from __future__ import annotations

import importlib.resources
import json
from pathlib import Path
from typing import Any, Dict, Tuple

SCHEMA_NAMES: Tuple[str, ...] = (
    "cell_evidence.v1.json",
    "parity_declaration.v1.json",
    "parity_report.v1.json",
    "parity_result.v1.json",
)
_SCHEMA_SET = frozenset(SCHEMA_NAMES)


def _resolve_filename(name: str) -> str:
    candidate = name if name.endswith(".json") else "{}.json".format(name)
    if candidate not in _SCHEMA_SET:
        raise ValueError(
            "Unknown parity schema {!r}; expected one of {}".format(name, sorted(SCHEMA_NAMES))
        )
    return candidate


def read_schema_bytes(name: str) -> bytes:
    """Return the raw UTF-8 JSON bytes for a published parity schema."""
    fname = _resolve_filename(name)
    return importlib.resources.files(__package__).joinpath(fname).read_bytes()


def load_schema(name: str) -> Dict[str, Any]:
    """Parse and return a published parity JSON Schema as a dictionary."""
    data = json.loads(read_schema_bytes(name).decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Schema {!r} did not decode to a JSON object".format(name))
    return data


def schema_path(name: str) -> Path:
    """Return the filesystem path to a published parity schema file."""
    fname = _resolve_filename(name)
    return Path(str(importlib.resources.files(__package__).joinpath(fname)))


__all__ = [
    "SCHEMA_NAMES",
    "load_schema",
    "read_schema_bytes",
    "schema_path",
]
