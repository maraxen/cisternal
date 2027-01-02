"""Which of an agent's declared limits each surface can carry (debt 4796). Pure: no I/O.

A surface that cannot carry a limit leaves the agent out and names the reason.
A surface that writes a limit it cannot confirm keeps the agent and prints a note.
An agent with no limit is written exactly as before, with no line printed.

What is known, and from where:
- Claude Code (plugin agents, code.claude.com docs, read 2027-01-01, not run):
  ``tools`` and ``disallowedTools`` are carried; ``permissionMode`` is ignored
  for plugin agents; an empty ``tools`` list is not described.
- Copilot (docs, not run): ``tools`` is carried, ``tools: []`` means no tools;
  no key is described for denied tools or a permission mode.
- opencode 1.17.11 (run offline with an empty HOME, ``opencode debug agent``):
  a ``tools`` list in an agent file makes the whole configuration invalid
  ("Expected object"), so no tool limit can be written.
- Cursor and Pi: not confirmed. The installed ``cursor-agent`` is a different
  program and answers nothing about agents, and pi's docs were not tried, so
  ``tools`` is written as before and noted. Denied tools, a permission mode or
  an empty list have no confirmed form there, so those agents are left out.
- Antigravity: every agent with a limit is left out (``antigravity_agent_skips``).
"""

from __future__ import annotations

from cisternal.assets.bundle import AgentAsset, AssetBundle

def _unreadable(agent: AgentAsset) -> list[str]:
    if not agent.unread_limits:
        return []
    return ["its source has settings that cannot be read: " + ", ".join(agent.unread_limits)]


def _denied_and_permission(agent: AgentAsset, *, why: str) -> list[str]:
    reasons: list[str] = []
    if agent.disallowed_tools:
        reasons.append(f"disallowedTools cannot be carried: {why}")
    if agent.permission_mode:
        reasons.append(f"permissionMode {agent.permission_mode!r} cannot be carried: {why}")
    return reasons


def limit_skip_reasons(surface: str, agent: AgentAsset) -> list[str]:
    """Why *surface* cannot carry *agent*'s limits; an empty list means the agent is written.

    Only limits are judged here. An agent without a body is never written, and
    an unknown key or an ignored empty list is a note (:func:`limit_notes`).
    """
    reasons = _unreadable(agent)
    if surface == "claude":
        if agent.permission_mode:
            reasons.append(
                f"permissionMode {agent.permission_mode!r} is ignored for plugin agents (Claude Code docs)"
            )
        if agent.no_tools:
            reasons.append("tools: [] is not described for Claude Code agents")
    elif surface == "copilot":
        reasons += _denied_and_permission(agent, why="Copilot's agent file has no key for it")
    elif surface == "cursor":
        reasons += _denied_and_permission(agent, why="how Cursor reads it is not confirmed")
        if agent.no_tools:
            reasons.append("tools: [] is not confirmed for Cursor")
    elif surface == "opencode":
        if agent.tools or agent.no_tools:
            reasons.append(
                "opencode rejects a tools list in an agent file (offline check, opencode 1.17.11: "
                "'Expected object'), so the tools cannot be written"
            )
        reasons += _denied_and_permission(agent, why="opencode's agent file is not known to carry it")
    elif surface == "pi":
        reasons += _denied_and_permission(agent, why="pi's AGENTS.md does not carry it")
        if agent.no_tools:
            reasons.append("tools: [] is not confirmed for pi")
    return reasons


def limit_notes(surface: str, agent: AgentAsset) -> list[str]:
    """Printed lines for what *surface* writes for *agent* without applying a setting."""
    lines = [
        f"note: agent {agent.name} exported to {surface}; not applied: {phrase}"
        for phrase in agent.reported_settings
    ]
    if surface in ("cursor", "pi") and agent.tools and not limit_skip_reasons(surface, agent):
        lines.append(
            f"note: agent {agent.name} exported to {surface} with tools as before; "
            f"how {surface} reads tools is not confirmed"
        )
    return lines


def carried_agents(surface: str, bundle: AssetBundle) -> tuple[AgentAsset, ...]:
    """The agents *surface* writes: those with a body and no limit it cannot carry."""
    return tuple(a for a in bundle.agents if a.body and not limit_skip_reasons(surface, a))


def left_out_lines(surface: str, bundle: AssetBundle) -> list[str]:
    """One line per agent with a body that *surface* leaves out, naming the reasons."""
    lines: list[str] = []
    for agent in bundle.agents:
        if not agent.body:
            continue
        reasons = limit_skip_reasons(surface, agent)
        if reasons:
            lines.append(
                f"left out agent {agent.name} (not exported to {surface}): " + "; ".join(reasons)
            )
    return lines
