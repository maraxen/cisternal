"""Sunset-dated v0.1.x consumer adapter aliases.

Sunset: remove in cisternal v0.2.0 (ecosystem spec 261211 §4.1 #8, OD-6(a)).
"""

from __future__ import annotations

from typing import Any

from cisternal.adapters.base import (
    DictEnvelopeAdapter,
    ErrorMessageEnvelopeAdapter,
    JsonStringEnvelopeAdapter,
    PassthroughEnvelopeAdapter,
)

__all__ = [
    "BathosAdapter",
    "ContemplexAdapter",
    "MyxcelAdapter",
    "XpeririAdapter",
]

# Deprecated direct class aliases preserved through v0.1.x so isinstance checks
# and -W error environments remain unaffected until v0.2.0 removal.
BathosAdapter = DictEnvelopeAdapter
ContemplexAdapter = PassthroughEnvelopeAdapter
XpeririAdapter = JsonStringEnvelopeAdapter


class MyxcelAdapter(ErrorMessageEnvelopeAdapter):
    """Deprecated alias for :class:`ErrorMessageEnvelopeAdapter` (remove in v0.2.0)."""

    def __init__(self, *args: Any, default_error_code: str = "MYXCEL_ERROR", **kwargs: Any) -> None:
        super().__init__(*args, default_error_code=default_error_code, **kwargs)
