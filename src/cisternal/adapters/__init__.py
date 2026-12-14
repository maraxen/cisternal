"""Consumer adapters: FastMCP v3 middleware, v2 decorator, CLI."""

from __future__ import annotations

from typing import Any

from cisternal.adapters.base import (
    AdapterBase,
    DictEnvelopeAdapter,
    ErrorMessageEnvelopeAdapter,
    JsonStringEnvelopeAdapter,
    NormalizedError,
    PassthroughAdapter,
    PassthroughEnvelopeAdapter,
)

__all__ = [
    "AdapterBase",
    "DictEnvelopeAdapter",
    "ErrorMessageEnvelopeAdapter",
    "JsonStringEnvelopeAdapter",
    "NormalizedError",
    "PassthroughAdapter",
    "PassthroughEnvelopeAdapter",
]


def __getattr__(name: str) -> Any:
    """Delegate deprecated v0.1.x adapter class aliases to ``_legacy_aliases``."""
    from cisternal.adapters import _legacy_aliases

    if name in _legacy_aliases.__all__:
        return getattr(_legacy_aliases, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
