"""Argument checks run before a child sees a call (FR-4). No fastmcp import here.

``re.fullmatch`` is used for patterns, not ``re.match`` with ``$``: ``$`` also matches before a
trailing newline, so ``"123\\n"`` would otherwise pass ``^[0-9]{1,10}$``.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from cisternal.gateway.config import ArgSpec


class ArgumentRefused(Exception):
    """An argument failed its schema. The message names the argument, never its value."""

    def __init__(self, argument: str, reason: str) -> None:
        super().__init__(f"argument {argument!r}: {reason}")
        self.argument = argument
        self.reason = reason


def check_arguments(
    specs: Mapping[str, ArgSpec],
    arguments: Mapping[str, Any],
    remotes: Sequence[str],
) -> None:
    """Raise ``ArgumentRefused`` if ``arguments`` does not match ``specs`` exactly."""
    for name in arguments:
        if name not in specs:
            raise ArgumentRefused(name, "unknown argument")
    for name, spec in specs.items():
        if name not in arguments:
            if spec.required:
                raise ArgumentRefused(name, "required argument is missing")
            continue
        _check_one(spec, arguments[name], remotes)


def _check_one(spec: ArgSpec, value: Any, remotes: Sequence[str]) -> None:
    if spec.type == "boolean":
        if not isinstance(value, bool):
            raise ArgumentRefused(spec.name, "must be a boolean")
        return
    if spec.type == "integer":
        # bool is a subclass of int, so exclude it explicitly.
        if type(value) is not int:
            raise ArgumentRefused(spec.name, "must be an integer")
        return
    # string
    if not isinstance(value, str):
        raise ArgumentRefused(spec.name, "must be a string")
    if spec.remote and value not in remotes:
        raise ArgumentRefused(spec.name, "is not one of the configured remotes")
    if spec.enum is not None and value not in spec.enum:
        raise ArgumentRefused(spec.name, "is not in the allowed set")
    if spec.pattern is not None and spec.pattern.fullmatch(value) is None:
        raise ArgumentRefused(spec.name, "does not match the allowed pattern")
