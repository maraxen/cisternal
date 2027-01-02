"""Bundle snapshots: a manifest's resolved assets as one JSON file.

A manifest (``.praxia/manifest.toml``) points at skill/agent/hook files
elsewhere in a source checkout, so it cannot ship inside a wheel. A snapshot
is the same :class:`AssetBundle` with every file's content inlined, written
once at dev/build time (``cisternal assets snapshot``) and shipped as package
data. ``cisternal.plugin`` reads it when no source checkout is available, so
an installed tool can install its own plugin without its repo.

The format is versioned (``schema``); readers reject versions they do not
know rather than guessing.
"""

from __future__ import annotations

import json
from typing import Any

from cisternal.assets.bundle import (
    AgentAsset,
    AssetBundle,
    BundleMetadata,
    CommandAsset,
    ConfigOptionAsset,
    HookSpecAsset,
    MarketplaceAsset,
    McpAsset,
    SkillAsset,
    TelemetryAsset,
)
from cisternal.assets.inspect_json import _serialize_bundle

SNAPSHOT_SCHEMA = 1

__all__ = ["SNAPSHOT_SCHEMA", "bundle_from_dict", "dumps_snapshot", "loads_snapshot"]


# McpAsset fields added in 0.1.1a14 (`[plugin.mcp] launch` / `uvx_from`).
_MCP_LATE_DEFAULTS = {"launch": "path", "uvx_from": ""}
_AGENT_LIMIT_DEFAULTS: dict[str, object] = {
    "no_tools": False,
    "disallowed_tools": [],
    "permission_mode": "",
    "reported_settings": [],
}
_SKILL_LATE_DEFAULTS = {
    "covers_families": [],
    "distinctive_strings": [],
}
_BUNDLE_LATE_DEFAULTS = {
    "families": {},
    "verbs": {},
    # Added with the telemetry/config-option fields (spec 261116_telemetry-config-layers).
    "telemetry": None,
    "config_options": [],
}


def dumps_snapshot(bundle: AssetBundle) -> str:
    """Serialize *bundle* deterministically (sorted keys, trailing newline)."""
    data = _serialize_bundle(bundle)
    # Fields added after schema 1 shipped are written only when non-default,
    # so upgrading cisternal does not make every already-committed snapshot
    # "stale" under `assets snapshot --check`. Readers default them back.
    for srv in data.get("mcp_servers", ()):
        for key, default in _MCP_LATE_DEFAULTS.items():
            if srv.get(key) == default:
                srv.pop(key)
    for skill in data.get("skills", ()):
        for key, default in _SKILL_LATE_DEFAULTS.items():
            if skill.get(key) in (default, [], ()):
                skill.pop(key)
    for agent in data.get("agents", ()):
        # Kept, even when empty, on an agent that would otherwise read as
        # unlimited: see _snapshot_reported_settings.
        if agent.get("tools") and not agent.get("unread_limits"):
            agent.pop("unread_limits", None)
        # Debt 4796 fields: written only when set, so an agent with no limit is byte-identical.
        for key, default in _AGENT_LIMIT_DEFAULTS.items():
            if agent.get(key) in (default, [], ()):
                agent.pop(key, None)
    # #6859: hook resources are written only when present (snapshots without them stay byte-identical).
    for hook in data.get("hook_specs", ()):
        if not hook.get("resources"):
            hook.pop("resources", None)
    for key, default in _BUNDLE_LATE_DEFAULTS.items():
        if data.get(key) in (default, {}, ()):
            data.pop(key)
    doc = {"schema": SNAPSHOT_SCHEMA, "bundle": data}
    return json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _snapshot_reported_settings(agent: dict[str, Any]) -> tuple[str, ...]:
    """``reported_settings`` of a stored agent, plus a line for an older snapshot.

    A snapshot written before limits were recorded cannot say whether an agent
    with no ``tools`` had one. Antigravity leaves such an agent out. Every other
    surface has always written it, so there it is kept and the line is printed.
    """
    reported = tuple(agent.get("reported_settings", ()))
    if "unread_limits" in agent or agent.get("tools"):
        return reported
    return (
        *reported,
        "limits not recorded in this snapshot; run `cisternal assets snapshot` again",
    )


def loads_snapshot(text: str) -> AssetBundle:
    """Parse a snapshot written by :func:`dumps_snapshot`. Raises ``ValueError`` if malformed."""
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        msg = f"bundle snapshot is not valid JSON: {exc}"
        raise ValueError(msg) from exc
    if not isinstance(doc, dict) or doc.get("schema") != SNAPSHOT_SCHEMA:
        found = doc.get("schema") if isinstance(doc, dict) else None
        msg = (
            f"unsupported bundle snapshot schema {found!r} (expected {SNAPSHOT_SCHEMA})"
        )
        raise ValueError(msg)
    if not isinstance(doc.get("bundle"), dict):
        msg = "malformed bundle snapshot: 'bundle' must be an object"
        raise ValueError(msg)
    return bundle_from_dict(doc["bundle"])


def bundle_from_dict(data: dict[str, Any]) -> AssetBundle:
    """Inverse of ``inspect_json._serialize_bundle``."""
    try:
        marketplace = data.get("marketplace")
        return AssetBundle(
            metadata=BundleMetadata(**data["metadata"]),
            commands=tuple(CommandAsset(**c) for c in data.get("commands", ())),
            mcp_servers=tuple(
                McpAsset(
                    name=m["name"],
                    command=tuple(m.get("command", ())),
                    env=tuple((k, v) for k, v in m.get("env", ())),
                    launch=m.get("launch", "path"),
                    uvx_from=m.get("uvx_from", ""),
                )
                for m in data.get("mcp_servers", ())
            ),
            skills=tuple(
                SkillAsset(
                    name=s["name"],
                    description=s.get("description", ""),
                    body=s.get("body", ""),
                    triggers=tuple(s.get("triggers", ())),
                    resources=tuple((p, c) for p, c in s.get("resources", ())),
                    when_to_use=s.get("when_to_use", ""),
                    paths=tuple(s.get("paths", ())),
                    argument_hint=s.get("argument_hint", ""),
                    arguments=tuple(s.get("arguments", ())),
                    disable_model_invocation=bool(
                        s.get("disable_model_invocation", False)
                    ),
                    user_invocable=bool(s.get("user_invocable", True)),
                    allowed_tools=tuple(s.get("allowed_tools", ())),
                    disallowed_tools=tuple(s.get("disallowed_tools", ())),
                    model=s.get("model", ""),
                    effort=s.get("effort", ""),
                    context=s.get("context", ""),
                    agent=s.get("agent", ""),
                    shell=s.get("shell", ""),
                    license=s.get("license", ""),
                    compatibility=s.get("compatibility", ""),
                    covers_families=tuple(s.get("covers_families", ())),
                    distinctive_strings=tuple(s.get("distinctive_strings", ())),
                )
                for s in data.get("skills", ())
            ),
            agents=tuple(
                AgentAsset(
                    name=a["name"],
                    description=a.get("description", ""),
                    tools=tuple(a.get("tools", ())),
                    model=a.get("model"),
                    body=a.get("body", ""),
                    unread_limits=tuple(a.get("unread_limits", ())),
                    no_tools=bool(a.get("no_tools", False)),
                    disallowed_tools=tuple(a.get("disallowed_tools", ())),
                    permission_mode=a.get("permission_mode", ""),
                    reported_settings=_snapshot_reported_settings(a),
                )
                for a in data.get("agents", ())
            ),
            hook_specs=tuple(
                HookSpecAsset(
                    event=h["event"],
                    matcher=h["matcher"],
                    script=h["script"],
                    tier=h.get("tier", ""),
                    surfaces=tuple(h.get("surfaces", ())),
                    content=h.get("content", ""),
                    resources=tuple((p, c) for p, c in h.get("resources", ())),
                )
                for h in data.get("hook_specs", ())
            ),
            marketplace=MarketplaceAsset(**marketplace) if marketplace else None,
            families={
                str(k): tuple(str(x) for x in v)
                for k, v in data.get("families", {}).items()
            },
            verbs=dict(data.get("verbs", {})),
            telemetry=(
                TelemetryAsset(**data["telemetry"]) if data.get("telemetry") else None
            ),
            config_options=tuple(
                ConfigOptionAsset(
                    key=o["key"],
                    type=o.get("type", "string"),
                    title=o.get("title", ""),
                    description=o.get("description", ""),
                    options=tuple(o.get("options", ())),
                    default=o.get("default"),
                )
                for o in data.get("config_options", ())
            ),
        )
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        msg = f"malformed bundle snapshot: {exc!r}"
        raise ValueError(msg) from exc
