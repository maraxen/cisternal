"""JCodeEmitter — the files jcode 0.81.1 reads from a project-local plugin.

Writes:
    ``.jcode/mcp.json``
        ``{"mcpServers": {name: {"command", "args"?, "env"?}}}``. jcode's docs
        name this file and the shape; jcode runs stdio (command) servers only.
    ``.jcode/skills/<name>/SKILL.md`` (plus resources beside it)
        One per ``bundle.skills`` entry with a non-empty body. The docs say
        skills load from ``./.jcode/skills/<name>/SKILL.md``.

Not written, by owner decision A (2026-12-31): ``plugin.json``,
``marketplace.json`` and ``agents/``. The jcode program does not refer to
any of them (checked as strings in jcode 0.81.1), so writing them only
suggested that jcode reads them. Nothing else is written.

``jcode_skips`` returns one line for each part of the bundle the export does
not write (agents, the marketplace, skills with no body, MCP servers with no
command). The CLI prints those lines, so nothing is left out silently.

Purity contract:
    PURE: zero I/O, zero filesystem access, no side effects.
    DETERMINISTIC: identical bundle -> identical dict on every call.
    FORWARD-SLASH PATHS: all keys use ``/`` as separator.
    NEVER-RAISE: degenerate input yields a valid dict.
"""

from __future__ import annotations

import json

from cisternal.assets.bundle import AssetBundle, McpAsset
from cisternal.export._markdown import format_skill_markdown
from cisternal.export.base import Emitter

_MCP_JSON_PATH = ".jcode/mcp.json"
_SKILLS_DIR = ".jcode/skills"


class JCodeEmitter(Emitter):
    """Emit an AssetBundle as the files jcode reads from a project."""

    def emit(self, bundle: AssetBundle) -> dict[str, str]:
        files: dict[str, str] = {}

        for skill in bundle.skills:
            if skill.body:
                files[f"{_SKILLS_DIR}/{skill.name}/SKILL.md"] = format_skill_markdown(skill)
                for resource_path, content in skill.resources:
                    files[f"{_SKILLS_DIR}/{skill.name}/{resource_path}"] = content

        servers = [srv for srv in bundle.mcp_servers if srv.command]
        if servers:
            mcp_obj = {"mcpServers": {srv.name: _mcp_server_obj(srv) for srv in servers}}
            files[_MCP_JSON_PATH] = json.dumps(mcp_obj, sort_keys=True, indent=2)

        return files


def jcode_skips(bundle: AssetBundle) -> list[str]:
    """One line per part of *bundle* that the jcode export does not write.

    Pure and never raises. The reason is given for each line.
    """
    lines: list[str] = []
    for agent in bundle.agents:
        lines.append(f"left out agent {agent.name}: jcode reads no agent files")
    if bundle.marketplace is not None:
        lines.append("left out marketplace: jcode does not read marketplace.json")
    for skill in bundle.skills:
        if not skill.body:
            lines.append(f"left out skill {skill.name}: no body")
    for srv in bundle.mcp_servers:
        if not srv.command:
            lines.append(
                f"left out MCP server {srv.name}: no command (jcode runs stdio servers only)"
            )
    return lines


def _mcp_server_obj(srv: McpAsset) -> dict[str, object]:
    command = srv.command
    obj: dict[str, object] = {"command": command[0]}
    if len(command) > 1:
        obj["args"] = list(command[1:])
    if srv.env:
        obj["env"] = dict(srv.env)
    return obj
