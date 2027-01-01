"""What an export leaves out, one line each, for the commands to print.

``assets export``, ``plugin export`` and ``plugin install`` all call
:func:`export_notes`, so a surface cannot be reported by one command and be
silent in another. Pure: no I/O.
"""

from __future__ import annotations

from cisternal.assets.bundle import AssetBundle


def export_notes(surface: str, bundle: AssetBundle) -> list[str]:
    """Lines about the parts of *bundle* that the *surface* export leaves out or cannot use."""
    if surface == "antigravity":
        from cisternal.export.antigravity import (  # noqa: PLC0415
            antigravity_agent_skips,
            antigravity_env_notes,
        )

        return [
            f"left out agent {name} (not exported to Antigravity): {reason}"
            for name, reason in antigravity_agent_skips(bundle)
        ] + antigravity_env_notes(bundle)
    if surface == "jcode":
        from cisternal.export.jcode import jcode_skips  # noqa: PLC0415

        return jcode_skips(bundle)
    if surface == "pi":
        from cisternal.export.pi import pi_mcp_note  # noqa: PLC0415

        note = pi_mcp_note(bundle)
        return [note] if note else []
    return []
