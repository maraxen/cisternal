"""AntigravityEmitter — real Antigravity plugin format (M13.1).

Historical note: prior to M13.1, this emitter produced a ``gemini-extension.json``
manifest (with ``agents``/``skills``/``commands`` name lists and an inline
``mcpServers`` key) plus Claude-shaped ``hooks/hooks.json`` and ``.mcp.json`` —
modeled on Claude Code's shape rather than Antigravity's actual plugin schema.
M13.1 replaces that with the real format, per praxia's in-progress
``crates/praxia-agent-assets/src/bundle_antigravity.rs`` (uncommitted as of
2026-07-21) plus manual confirmation that Antigravity plugins auto-discover
at ``~/.gemini/config/plugins/<name>/`` and that skills/hooks/MCP are the only
plugin-bundled surfaces — Antigravity has no file-based agent registration.

Output files (non-rust-parity mode):
    ``plugin.json`` (plugin root, NOT under a ``.claude-plugin/``-style dir)
        Always present. Fields: ``name``, ``description`` only — no
        ``version``, no ``contextFileName``, no ``settings``, no
        ``agents``/``skills``/``commands`` arrays.

    ``skills/<name>/SKILL.md``
        One per ``bundle.skills`` entry with a non-empty ``body``
        (fail-closed). Rendered via ``format_skill_markdown``.

    ``hooks.json`` (plugin root, NOT ``hooks/hooks.json``)
        Present only when ``bundle.hook_specs`` filtered for the
        "antigravity" surface is non-empty. Antigravity-specific schema, not
        Claude's: entries nest one level deeper under an arbitrary top-level
        key (the bundle's own name), only ``PreToolUse``/``PostToolUse`` are
        supported (other events are silently dropped), entries sharing a
        matcher aggregate into one ``hooks`` list, and the ``Bash`` matcher
        remaps to ``run_command``. Built via
        ``cisternal.export.hooks.build_antigravity_hooks``.

    ``scripts/<script>``
        One per hook spec (filtered for "antigravity") with non-empty
        ``content`` — the manifest populates this only when the hook_specs
        entry sets a ``path`` key (mirrors how skills/agents load a body
        from a ``path``). Specs without a ``path`` emit no script file, same
        as before M13.2.

    ``mcp_config.json`` (plugin root, NOT ``.mcp.json``)
        Present only when ``bundle.mcp_servers`` is non-empty:
        ``{"mcpServers": {name: {"command": <first token>, "args": [...rest], "env": {...}}}}``
        — command is split into a bare string plus an args array, unlike
        Claude's ``{"command": [...]}`` array-only shape. ``env`` is present
        only when non-empty. An entry whose value is exactly its own
        placeholder (``KEY = "${KEY}"``) is left out, because the server
        inherits KEY and agy would pass the literal text (debt 3417). A
        renamed or embedded placeholder is kept and printed by name by
        ``antigravity_env_notes``. Literal values are unchanged.

``agents/<name>.md`` (debt 2954)
    One per ``bundle.agents`` entry with a body and a description. Frontmatter
    carries ``name`` and ``description`` (quoted when YAML needs it), then the body. ``agy`` loads an agent only when those two keys exist, and
    a ``tools`` value that is not a YAML list makes the loader skip the agent.
    No ``model`` key is written. An agent with a tool limit, or with any
    setting in its source that cisternal does not know, is left out, never
    exported with wider access: no source in the installed agy lists the tool
    names its ``tools`` field accepts (validator acceptance proves nothing), so
    ``_AGY_AGENT_TOOLS`` translates no name. See
    ``.praxia/docs/research/261231_antigravity-agent-tools.md``.
    ``antigravity_agent_skips`` names each agent left out and why; the install
    and export commands print those lines.

NOT emitted, intentionally:
    - A rules directory — Antigravity rules load only from ``rules/*.md`` with
      a ``trigger`` key, and AssetBundle has no rule asset.

M13.2 resolved two gaps left open by M13.1, deliberately diverging from
praxia's current WIP reference rather than copying it as-is — flagging both
since they're judgment calls, not confirmed against a live Antigravity test:
    - MCP ``env`` vars now pass through. Praxia's WIP adapter drops them
      entirely; there's no evidence Antigravity's mcp_config.json schema
      rejects an ``env`` key (every other MCP client config here supports
      one), so silently matching what looks more like an upstream oversight
      than a deliberate omission seemed worse than the alternative. Worth
      confirming empirically, and reconciling with praxia's side once it
      lands.
    - Hook script bodies now bundle into ``scripts/<script>`` when the
      manifest gives the hook_specs entry a ``path`` (new: ``HookSpecAsset.
      content``, populated the same way skill/agent bodies already are).
      Specs without a ``path`` still reference ``spec.script`` as a literal
      command, same as Claude/Cursor/Copilot — switching to a ``./scripts/``
      reference without a bundled file would just dangle, so that path is
      deliberately NOT unconditional the way praxia's adapter is.

The rust-parity codepath (``antigravity_rust.py``) is untouched — it is
pinned to praxia's last-*committed* Antigravity shape (still the old
Claude-mirroring layout) and should be updated separately once praxia
commits its own rewrite and regenerates conformance goldens.
"""

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath

from cisternal.assets.bundle import AgentAsset, AssetBundle
from cisternal.export._markdown import _yaml_scalar, format_skill_markdown
from cisternal.export.antigravity_rust import emit_antigravity_rust_parity
from cisternal.export.base import Emitter
from cisternal.export.hooks import build_antigravity_hooks, hooks_for_surface

_PLUGIN_JSON_PATH = "plugin.json"
_HOOKS_JSON_PATH = "hooks.json"
_MCP_JSON_PATH = "mcp_config.json"
# The variable name only: the rest of ``${NAME:-default}`` may be a secret.
_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)[^}]*\}")
# Characters YAML does not allow as written: agy skips an agent that has one.
_NOT_YAML = re.compile("[\x7f-\x84\x86-\x9f\ud800-\udfff\ufffe\uffff]")

# Source tool name -> agy agent tool name. Empty on purpose: no source in the
# installed agy lists the names its agent ``tools`` field accepts, and an
# unknown name is accepted silently, so acceptance is no evidence of a limit.
# Any agent with a tool limit is therefore left out (owner decision B).
_AGY_AGENT_TOOLS: dict[str, str] = {}


def _has_limit(agent: AgentAsset) -> bool:
    """True when the agent has a limit this export does not carry (debt 4796)."""
    return bool(
        agent.unread_limits
        or agent.reported_settings
        or agent.disallowed_tools
        or agent.permission_mode
        or agent.no_tools
    )


def _limit_names(agent: AgentAsset) -> list[str]:
    names = [*agent.unread_limits, *agent.reported_settings]
    if agent.disallowed_tools:
        names.append("disallowedTools")
    if agent.permission_mode:
        names.append("permissionMode")
    if agent.no_tools:
        names.append("tools: []")
    return names


def antigravity_agent_skips(bundle: AssetBundle) -> list[tuple[str, str]]:
    """Return ``(agent name, reason)`` for each agent the export leaves out.

    Pure and never raises: an agent is left out when it has no body, no
    description, a limit the bundle does not carry (unread, unknown, denied
    tools, a permission mode or an empty tools list), or a tool limit that has
    a name not in ``_AGY_AGENT_TOOLS``.
    """
    skips: list[tuple[str, str]] = []
    for agent in bundle.agents:
        if not agent.body:
            skips.append((agent.name, "no body"))
        elif not agent.description:
            skips.append((agent.name, "no description (agy needs one)"))
        elif _NOT_YAML.search(agent.name + agent.description):
            skips.append((agent.name, "its name or description has a control character"))
        elif _has_limit(agent):
            skips.append(
                (
                    agent.name,
                    "its source has settings that may limit it and cannot be carried over: "
                    + ", ".join(_limit_names(agent)),
                )
            )
        else:
            untranslated = [t for t in agent.tools if t not in _AGY_AGENT_TOOLS]
            if untranslated:
                skips.append(
                    (
                        agent.name,
                        "tool limit cannot be translated for Antigravity: "
                        + ", ".join(untranslated),
                    )
                )
    return skips


def _inherited_placeholder(key: str, value: str) -> bool:
    """True for an env entry whose value is exactly its own placeholder, ``KEY = "${KEY}"``.

    The server inherits KEY from the environment, so the entry would only
    shadow it: agy would pass the literal text ``${KEY}``.
    """
    return value == "${" + key + "}"


def antigravity_env_notes(bundle: AssetBundle) -> list[str]:
    """One line per MCP env entry that keeps placeholder text (debt 3417).

    A placeholder that is renamed or embedded in other text cannot work by
    inheritance, so the export keeps it as written. Only the placeholder names
    are printed, never the whole value.
    """
    notes: list[str] = []
    for srv in bundle.mcp_servers:
        for key, value in srv.env:
            if _inherited_placeholder(key, value):
                continue
            names = _PLACEHOLDER.findall(value)
            if names:
                notes.append(
                    f"MCP server {srv.name!r}: env {key!r} keeps placeholder(s) "
                    f"{', '.join(names)}; agy passes placeholder text as a literal value"
                )
    return notes


def _agent_markdown(agent: AgentAsset) -> str:
    body = agent.body if agent.body.endswith("\n") else agent.body + "\n"
    return (
        "---\n"
        f"name: {_yaml_scalar(agent.name)}\n"
        f"description: {_yaml_scalar(agent.description)}\n"
        "---\n"
        f"{body}"
    )


class AntigravityEmitter(Emitter):
    """Emit an AssetBundle as an Antigravity plugin directory.

    Pure, deterministic, never-raises. See module docstring for the full
    output file set and the M13.1 real-plugin-format spec.
    """

    def __init__(self, *, rust_parity: bool = False) -> None:
        self._rust_parity = rust_parity

    def emit(self, bundle: AssetBundle) -> dict[str, str]:
        """Render *bundle* to the Antigravity plugin file dict.

        Args:
            bundle: The :class:`~cisternal.assets.bundle.AssetBundle` to render.

        Returns:
            Legacy mode: plugin.json + skills/hooks.json/mcp_config.json files.
            Rust parity mode (M12.3): praxia-shaped file set matching praxia's
                last-committed (pre-M13.1) Antigravity adapter.
        """
        if self._rust_parity:
            return emit_antigravity_rust_parity(bundle)

        files: dict[str, str] = {}

        plugin_json = {
            "name": bundle.metadata.name,
            "version": bundle.metadata.version,
            "description": bundle.metadata.description or "",
        }
        files[_PLUGIN_JSON_PATH] = json.dumps(plugin_json, sort_keys=True, indent=2)

        left_out = {name for name, _reason in antigravity_agent_skips(bundle)}
        for agent in bundle.agents:
            if agent.name not in left_out:
                files[f"agents/{agent.name}.md"] = _agent_markdown(agent)

        for skill in bundle.skills:
            if skill.body:
                files[f"skills/{skill.name}/SKILL.md"] = format_skill_markdown(skill)
                for resource_path, content in skill.resources:
                    files[f"skills/{skill.name}/{resource_path}"] = content


        hook_specs = hooks_for_surface(bundle.hook_specs, "antigravity")
        if hook_specs:
            hooks_root = build_antigravity_hooks(hook_specs, bundle.metadata.name)
            if hooks_root.get(bundle.metadata.name):
                files[_HOOKS_JSON_PATH] = json.dumps(hooks_root, sort_keys=True, indent=2)
                for spec in hook_specs:
                    if spec.content and spec.event in ("PreToolUse", "PostToolUse"):
                        files[f"scripts/{spec.script}"] = spec.content
                        # #6859: resources sit beside the script they serve.
                        script_dir = PurePosixPath(spec.script).parent
                        for res_name, res_content in spec.resources:
                            res_path = (
                                res_name
                                if script_dir == PurePosixPath(".")
                                else f"{script_dir.as_posix()}/{res_name}"
                            )
                            # setdefault: a resource never overwrites a script (#6859 review).
                            files.setdefault(f"scripts/{res_path}", res_content)


        if bundle.mcp_servers:
            mcp_servers: dict[str, object] = {}
            for srv in bundle.mcp_servers:
                command = list(srv.command)
                server_obj: dict[str, object] = {
                    "command": command[0] if command else "",
                }
                if len(command) > 1:
                    server_obj["args"] = command[1:]
                env = {
                    key: value
                    for key, value in srv.env
                    if not _inherited_placeholder(key, value)
                }
                if env:
                    server_obj["env"] = env
                mcp_servers[srv.name] = server_obj
            files[_MCP_JSON_PATH] = json.dumps(
                {"mcpServers": mcp_servers},
                sort_keys=True,
                indent=2,
            )

        return files
