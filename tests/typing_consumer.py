"""Typed consumer of cisternal's lazy exports (debt 4245).

Checked by `ty check` in tests/test_lazy_export_types.py. Never imported or run.
"""

from __future__ import annotations

from pathlib import Path

import cisternal


def record_step(arguments: dict[str, object]) -> dict[str, object]:
    shape = cisternal.compute_arg_shape(arguments)
    if hasattr(cisternal, "codepath"):
        cisternal.codepath("consumer.record_step", regime="closed", cwd=Path.cwd())
    return shape


def mount(server: object) -> object:
    return cisternal.wire(server, registry="consumer", expected=["ping"])


def export(files: dict[str, str], out: Path) -> None:
    cisternal.write_bundle(files, out, dry_run=True)
