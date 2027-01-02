"""What an export leaves out, one line each, for the commands to print.

``assets export``, ``plugin export`` and ``plugin install`` all call
:func:`export_notes`, so a surface cannot be reported by one command and be
silent in another. :func:`export_notes` is pure.
"""

from __future__ import annotations

from pathlib import Path

from cisternal.assets.bundle import AssetBundle

# Where each surface looks for an agent file. jcode and pi read none.
_AGENT_FILES = {
    "antigravity": "agents/{}.md",
    "claude": "agents/{}.md",
    "copilot": "agents/{}.agent.md",
    "cursor": "agents/{}.agent.md",
    "opencode": ".opencode/agents/{}.md",
}


def leftover_agent_files(
    surface: str, bundle: AssetBundle, files: dict[str, str], out: Path
) -> list[Path]:
    """Files in *out* for agents left out over a limit, e.g. from an earlier export.

    The writer never deletes, so the tool would still load such an agent, with
    the access that file gives it. Reads the file system; changes nothing.
    """
    pattern = _AGENT_FILES.get(surface)
    if pattern is None:
        return []
    paths = [pattern.format(name) for name in _limited_names(surface, bundle)]
    return [out / p for p in dict.fromkeys(paths) if p not in files and (out / p).is_file()]


def leftover_line(path: Path) -> str:
    return (
        f"still there: {path} belongs to an agent this export leaves out. "
        "The tool can still load it, perhaps with more access than the agent should have. "
        "Use another --out, or delete the file if an earlier export wrote it"
    )


def _limited_names(surface: str, bundle: AssetBundle) -> list[str]:
    """Agents *surface* leaves out because of a limit (not for want of a body or description)."""
    from cisternal.export.agent_limits import limit_skip_reasons  # noqa: PLC0415

    if surface == "antigravity":
        from cisternal.export.antigravity import has_limit  # noqa: PLC0415

        return [a.name for a in bundle.agents if a.tools or has_limit(a)]
    return [a.name for a in bundle.agents if limit_skip_reasons(surface, a)]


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
        return [*([note] if note else []), *_agent_lines(surface, bundle)]
    if surface in ("claude", "copilot", "cursor", "opencode"):
        return _agent_lines(surface, bundle)
    return []


def _agent_lines(surface: str, bundle: AssetBundle) -> list[str]:
    """Agents *surface* leaves out (with the reason), then notes on the agents it writes."""
    from cisternal.export.agent_limits import (  # noqa: PLC0415
        left_out_lines,
        limit_notes,
        limit_skip_reasons,
    )

    lines = left_out_lines(surface, bundle)
    for agent in bundle.agents:
        if agent.body and not limit_skip_reasons(surface, agent):
            lines.extend(limit_notes(surface, agent))
    return lines
