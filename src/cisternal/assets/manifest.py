"""Manifest-driven asset source (M3.1a spec L4, L12)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import yaml

from cisternal.assets.bundle import (
    AgentAsset,
    AssetBundle,
    BundleMetadata,
    ConfigOptionAsset,
    HookSpecAsset,
    LoadReport,
    MarketplaceAsset,
    McpAsset,
    SkillAsset,
    TelemetryAsset,
)
from cisternal.assets.manifest_extensions import validate_extension_sections
from cisternal.assets.skill_schema import (
    check_skill,
    dropped_keys,
    norm_key,
    parse_frontmatter,
    skill_fields,
)


class ManifestAssetSource:
    """Load assets from a praxia-style ``.praxia/manifest.toml`` file."""

    def __init__(self, manifest_path: Path | str) -> None:
        self._manifest_path = Path(manifest_path)
        # Praxia: <plugin_root>/.praxia/manifest.toml — paths are plugin-root-relative.
        self._root = self._manifest_path.parent.parent

    def load(self) -> LoadReport:
        warnings: list[str] = []
        try:
            raw = tomllib.loads(self._manifest_path.read_text(encoding="utf-8"))
        except OSError as exc:
            warnings.append(f"manifest unreadable: {self._manifest_path}: {exc}")
            return _empty_report(warnings)
        except tomllib.TOMLDecodeError as exc:
            warnings.append(f"manifest TOML invalid: {exc}")
            return _empty_report(warnings)

        plugin = raw.get("plugin")
        if not isinstance(plugin, dict):
            warnings.append("manifest missing [plugin] table")
            return _empty_report(warnings)

        name = str(plugin.get("name") or "")
        version = str(plugin.get("version") or "0.0.0")
        description = str(plugin.get("description") or "")
        if not name:
            warnings.append("plugin.name is empty")

        metadata = BundleMetadata(
            name=name or "unknown", version=version, description=description
        )

        skills = _load_skills(plugin, self._root, warnings)
        agents = _load_agents(plugin, self._root, warnings)
        hook_specs = _load_hook_specs(plugin, self._root, warnings)
        mcp_servers = _load_mcp(plugin, name, warnings)
        marketplace = _load_marketplace(plugin, name)
        # [plugin.export_command] is praxia session argv, not command-file paths.
        commands = ()
        warnings.extend(validate_extension_sections(plugin, self._root))
        families = _load_families(raw, plugin, name, warnings)
        verbs = _load_verbs(raw, plugin)
        config_options = _load_config_options(plugin, warnings)
        telemetry = _load_telemetry(plugin, config_options, warnings)

        bundle = AssetBundle(
            metadata=metadata,
            commands=commands,
            mcp_servers=mcp_servers,
            skills=skills,
            agents=agents,
            hook_specs=hook_specs,
            marketplace=marketplace,
            families=families,
            verbs=verbs,
            telemetry=telemetry,
            config_options=config_options,
        )
        return LoadReport(bundle=bundle, warnings=tuple(warnings))


def _load_families(
    raw: dict[str, Any],
    plugin: dict[str, Any],
    plugin_name: str,
    warnings: list[str],
) -> dict[str, tuple[str, ...]]:
    families: dict[str, list[str]] = {}
    for src in (raw.get("families"), plugin.get("families")):
        if not isinstance(src, dict):
            continue
        for fam_name, members in src.items():
            if fam_name not in families:
                families[fam_name] = []
            items = members if isinstance(members, list) else [members]
            for item in items:
                tool_key = str(item).strip()
                if not tool_key:
                    continue
                if "/" not in tool_key:
                    if plugin_name:
                        tool_key = f"{plugin_name}/{tool_key}"
                    else:
                        warnings.append(
                            f"bare tool name {tool_key!r} in family {fam_name!r} "
                            "has no server prefix and manifest has no plugin name"
                        )
                if tool_key not in families[fam_name]:
                    families[fam_name].append(tool_key)
    return {k: tuple(v) for k, v in sorted(families.items())}


def _load_verbs(raw: dict[str, Any], plugin: dict[str, Any]) -> dict[str, Any]:
    verbs: dict[str, Any] = {}
    for src in (raw.get("verbs"), plugin.get("verbs")):
        if isinstance(src, dict):
            verbs.update(src)
    return verbs


def _empty_report(warnings: list[str]) -> LoadReport:
    meta = BundleMetadata(name="unknown", version="0.0.0")
    return LoadReport(bundle=AssetBundle(metadata=meta), warnings=tuple(warnings))


def _read_text(path: Path, warnings: list[str], label: str) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        warnings.append(f"{label}: missing or unreadable: {path}: {exc}")
        return None
    except UnicodeDecodeError as exc:
        # #6859 review: a non-UTF-8 file warns instead of raising out of load().
        warnings.append(f"{label}: not valid UTF-8: {path}: {exc}")
        return None
    except ValueError as exc:
        # #6859 review: a NUL byte in a path raises ValueError, not OSError.
        warnings.append(f"{label}: not a usable path: {path!r}: {exc}")
        return None


_SKILL_RESOURCE_DIRS = ("references", "scripts", "assets")


def _load_skill_resources(
    skill_dir: Path, name: str, warnings: list[str]
) -> tuple[tuple[str, str], ...]:
    """Walk a skill's ``references/``/``scripts/``/``assets/`` sibling dirs.

    Returns ``(relative_path, content)`` pairs, forward-slash paths, sorted
    for determinism. Non-UTF-8 files are skipped with a warning rather than
    raising (fail-open, matching ``_read_text``'s convention) — a binary
    asset (e.g. a real image) isn't supported by this text-only bundle
    format yet, but one bad file shouldn't drop the rest of the skill.
    """
    resources: list[tuple[str, str]] = []
    for subdir_name in _SKILL_RESOURCE_DIRS:
        subdir = skill_dir / subdir_name
        if not subdir.is_dir():
            continue
        for path in sorted(subdir.rglob("*")):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
                continue
            try:
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                warnings.append(f"skill {name!r}: unreadable resource {path}: {exc}")
                continue
            resources.append((path.relative_to(skill_dir).as_posix(), content))
    return tuple(resources)


def _load_skills(
    plugin: dict[str, object],
    root: Path,
    warnings: list[str],
) -> tuple[SkillAsset, ...]:
    entries = plugin.get("skills")
    if not isinstance(entries, list):
        return ()
    skills: list[SkillAsset] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        rel = str(entry.get("path") or "")
        if not name or not rel:
            warnings.append(f"skill entry missing name or path: {entry!r}")
            continue
        skill_path = root / rel
        text = _read_text(skill_path, warnings, f"skill {name!r}")
        raw = text if text is not None else ""

        # Strip any existing SKILL.md frontmatter (mirrors _load_agents /
        # _parse_agent_markdown) so format_skill_markdown's own frontmatter
        # block on export isn't doubled up with the source file's own.
        fm, body = _split_frontmatter(raw)

        label = f"skill {name!r}"
        fm_keys = parse_frontmatter(fm, warnings, label)
        entry_keys = {norm_key(str(k)): v for k, v in entry.items()}

        manifest_description = str(entry.get("description") or "")
        description = (
            manifest_description
            or str(fm_keys.get("description") or "")
            or _parse_scalar_field(fm, "description")
        )

        # Legacy ``triggers``: the manifest entry's phrases, then any extra ones
        # in the SKILL.md's own key (deduplicated, order kept).
        triggers: tuple[str, ...] = ()
        for raw_triggers in (entry.get("triggers"), fm_keys.get("triggers")):
            if isinstance(raw_triggers, list):
                triggers += tuple(
                    str(t) for t in raw_triggers if str(t) not in triggers
                )

        fields = skill_fields((entry_keys, fm_keys), warnings, label)
        for key in dropped_keys(fm_keys):
            warnings.append(
                f"{label}: frontmatter key {key!r} is not carried by export"
            )

        resources = _load_skill_resources(skill_path.parent, name, warnings)

        skill = SkillAsset(
            name=name,
            description=description,
            body=body,
            triggers=triggers,
            resources=resources,
            **fields,
        )
        warnings.extend(check_skill(skill))
        skills.append(skill)
    return tuple(skills)


def _load_agents(
    plugin: dict[str, object],
    root: Path,
    warnings: list[str],
) -> tuple[AgentAsset, ...]:
    entries = plugin.get("agents")
    if not isinstance(entries, list):
        return ()
    agents: list[AgentAsset] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        rel = str(entry.get("path") or "")
        if not name or not rel:
            warnings.append(f"agent entry missing name or path: {entry!r}")
            continue
        manifest_tools = entry.get("tools")
        tools_from_manifest: tuple[str, ...] = ()
        if isinstance(manifest_tools, list) and manifest_tools:
            tools_from_manifest = tuple(str(t) for t in manifest_tools)

        text = _read_text(root / rel, warnings, f"agent {name!r}")
        if text is None:
            agents.append(
                AgentAsset(
                    name=name,
                    tools=tools_from_manifest,
                    unread_limits=_unread_agent_limits(entry, "", ()),
                )
            )
            continue

        fm_tools, body = _parse_agent_markdown(text)
        tools = tools_from_manifest if tools_from_manifest else fm_tools
        desc = str(entry.get("description") or "") or None
        agents.append(
            AgentAsset(
                name=name,
                description=desc or "",
                tools=tools,
                body=body,
                unread_limits=_unread_agent_limits(entry, text, fm_tools),
            )
        )
    return tuple(agents)


_HOOK_FILE_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")


def _safe_hook_file_name(name: str) -> bool:
    """True when *name* is a plain file name that may be bundled (#6859 review)."""
    return name not in ("", ".", "..") and _HOOK_FILE_NAME_RE.fullmatch(name) is not None


def _inside_root(root: Path, rel: str) -> Path | None:
    """Return ``root / rel`` resolved, or None when it escapes *root* (#6859 review).

    Never raises: a NUL byte or another unusable path yields None, so the caller
    warns and skips instead of letting ``load()`` raise.
    """
    try:
        candidate = (root / rel).resolve()
        return candidate if candidate.is_relative_to(root.resolve()) else None
    except (OSError, ValueError, RuntimeError):
        return None


def _load_hook_script(
    script: str, rel: str, root: Path, warnings: list[str]
) -> str:
    """Return the bundled body for a hook entry's ``path``, or ``""`` (#6859 review).

    A refused entry keeps ``content == ""``, so its command stays the literal
    ``script`` and nothing is written into the bundle.
    """
    label = f"hook script {script!r}"
    if any(ch.isspace() for ch in script) or "\\" in script:
        warnings.append(
            f"{label}: script has whitespace or a backslash, so it cannot name a "
            "bundled file; not bundled"
        )
        return ""
    # #6859 review: the Antigravity exporter writes scripts/<script> from the whole
    # string, so a '..' segment would give a bundle key that the sink refuses.
    if ".." in script.split("/"):
        warnings.append(f"{label}: script has a '..' segment; not bundled")
        return ""
    name = Path(script).name
    if not _safe_hook_file_name(name):
        warnings.append(
            f"{label}: file name {name!r} has characters outside [A-Za-z0-9._-]; "
            "not bundled"
        )
        return ""
    target = _inside_root(root, rel)
    if target is None:
        warnings.append(
            f"{label}: path {rel!r} resolves outside the manifest root or is not a "
            "usable path; not bundled"
        )
        return ""
    text = _read_text(target, warnings, label)
    if text is None:
        return ""
    if not text:
        warnings.append(f"{label}: file {rel!r} is empty; not bundled")
        return ""
    return text


def _load_hook_specs(
    plugin: dict[str, object],
    root: Path,
    warnings: list[str],
) -> tuple[HookSpecAsset, ...]:
    entries = plugin.get("hook_specs")
    if not isinstance(entries, list):
        return ()
    specs: list[HookSpecAsset] = []
    # Bundle file name -> body, claimed in manifest order (#6859 review). The
    # Claude exporter writes every bundled script and resource into one
    # hooks/scripts/ directory, so a name may be claimed once with one body.
    claimed: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        event = str(entry.get("event") or "")
        matcher = str(entry.get("matcher") or "")
        script = str(entry.get("script") or "")
        if not event or not script:
            continue
        tier = str(entry.get("tier") or "")
        surfaces_raw = entry.get("surfaces")
        surfaces: tuple[str, ...] = ()
        if isinstance(surfaces_raw, list):
            surfaces = tuple(str(s) for s in surfaces_raw)

        content = ""
        rel = str(entry.get("path") or "")
        if rel:
            content = _load_hook_script(script, rel, root, warnings)
        if content:
            name = Path(script).name
            previous = claimed.setdefault(name, content)
            if previous != content:
                warnings.append(
                    f"hook script {script!r}: file name {name!r} collides with an "
                    "earlier hook file of different content; not bundled"
                )
                content = ""

        resources: list[tuple[str, str]] = []
        resources_raw = entry.get("resources")
        if isinstance(resources_raw, list) and resources_raw:
            if not rel:
                warnings.append(
                    f"hook script {script!r}: 'resources' ignored because it has no 'path'"
                )
            elif content:
                for res_rel_raw in resources_raw:
                    res_rel = str(res_rel_raw)
                    res_name = Path(res_rel).name
                    label = f"hook resource {res_rel!r}"
                    if not _safe_hook_file_name(res_name):
                        warnings.append(
                            f"{label}: file name {res_name!r} has characters outside "
                            "[A-Za-z0-9._-]; skipped"
                        )
                        continue
                    target = _inside_root(root, res_rel)
                    if target is None:
                        warnings.append(
                            f"{label}: resolves outside the manifest root or is not a "
                            "usable path; skipped"
                        )
                        continue
                    text = _read_text(target, warnings, label)
                    if text is None:
                        continue
                    if not text:
                        warnings.append(f"{label}: file is empty; skipped")
                        continue
                    previous = claimed.setdefault(res_name, text)
                    if previous != text:
                        warnings.append(
                            f"{label}: file name {res_name!r} collides with another hook "
                            "file of different content; skipped"
                        )
                        continue
                    resources.append((res_name, text))

        specs.append(
            HookSpecAsset(
                event=event,
                matcher=matcher,
                script=script,
                tier=tier,
                surfaces=surfaces,
                content=content,
                resources=tuple(resources),
            )
        )
    return tuple(specs)


def _load_mcp(
    plugin: dict[str, object], plugin_name: str, warnings: list[str]
) -> tuple[McpAsset, ...]:
    from cisternal.assets.launch import LAUNCH_MODES  # noqa: PLC0415

    mcp = plugin.get("mcp")
    if not isinstance(mcp, dict):
        return ()
    command = mcp.get("command")
    if not isinstance(command, list) or not command:
        return ()
    argv = tuple(str(part) for part in command)
    launch = str(mcp.get("launch") or "path")
    if launch not in LAUNCH_MODES:
        warnings.append(
            f"plugin.mcp.launch {launch!r} is not one of {LAUNCH_MODES}; using 'path'"
        )
        launch = "path"
    uvx_from = str(mcp.get("uvx_from") or "")
    if uvx_from and launch != "uvx":
        warnings.append(
            "plugin.mcp.uvx_from is set but launch is not 'uvx'; it is ignored"
        )
    return (
        McpAsset(
            name=plugin_name or "mcp", command=argv, launch=launch, uvx_from=uvx_from
        ),
    )


_CONFIG_OPTION_TYPES = ("string", "number", "boolean", "directory", "file")


def _load_config_options(
    plugin: dict[str, object], warnings: list[str]
) -> tuple[ConfigOptionAsset, ...]:
    """Read ``[plugin.config.<key>]`` tables into user-configurable plugin options.

    Invalid entries are skipped with a warning (never-raise load). Claude Code requires ``type``,
    ``title`` and ``description``; a missing ``title`` falls back to the key and a missing
    ``description`` is a warning. ``options`` needs a ``string`` type and holds strings; a string
    ``default`` must be one of the ``options`` when there are any.
    """
    table = plugin.get("config")
    if table is None:
        return ()
    if not isinstance(table, dict):
        warnings.append("plugin.config must be a table of option tables")
        return ()
    found: list[ConfigOptionAsset] = []
    for key, raw in table.items():
        where = f"plugin.config.{key}"
        if not isinstance(raw, dict):
            warnings.append(f"{where} must be a table")
            continue
        opt_type = str(raw.get("type") or "")
        if opt_type not in _CONFIG_OPTION_TYPES:
            warnings.append(
                f"{where}.type {opt_type!r} is not one of {_CONFIG_OPTION_TYPES}; option skipped"
            )
            continue
        description = str(raw.get("description") or "")
        if not description:
            warnings.append(f"{where}.description is empty (Claude Code requires one)")
        raw_options = raw.get("options", ())
        if not isinstance(raw_options, (list, tuple)) or not all(
            isinstance(o, str) for o in raw_options
        ):
            warnings.append(f"{where}.options must be a list of strings; option skipped")
            continue
        options = tuple(str(o) for o in raw_options)
        if options and opt_type != "string":
            warnings.append(f"{where}.options is only valid on a string option; option skipped")
            continue
        default = raw.get("default")
        if default is not None and not isinstance(default, (str, bool, int, float)):
            warnings.append(f"{where}.default must be a string, number or boolean; option skipped")
            continue
        if isinstance(default, str) and options and default not in options:
            warnings.append(f"{where}.default {default!r} is not one of options {options!r}")
        found.append(
            ConfigOptionAsset(
                key=str(key),
                type=opt_type,
                title=str(raw.get("title") or key),
                description=description,
                options=options,
                default=default,
            )
        )
    return tuple(found)


def _load_telemetry(
    plugin: dict[str, object],
    config_options: tuple[ConfigOptionAsset, ...],
    warnings: list[str],
) -> TelemetryAsset | None:
    """Read ``[plugin.telemetry]`` and check it against the declared options."""
    table = plugin.get("telemetry")
    if table is None:
        return None
    if not isinstance(table, dict):
        warnings.append("plugin.telemetry must be a table")
        return None
    names = {}
    for key in ("consumer", "plugin", "spans_option", "shadow_option"):
        value = table.get(key)
        if not isinstance(value, str) or not value.strip():
            warnings.append(f"plugin.telemetry.{key} must be a non-empty string; telemetry table skipped")
            return None
        names[key] = value.strip()
    defaults: dict[str, bool] = {}
    for key in ("spans_default", "shadow_default"):
        value = table.get(key, False)
        if not isinstance(value, bool):
            warnings.append(f"plugin.telemetry.{key} must be true or false; using false")
            value = False
        defaults[key] = value
    declared = {o.key for o in config_options}
    for key in ("spans_option", "shadow_option"):
        if names[key] not in declared:
            warnings.append(
                f"plugin.telemetry.{key} {names[key]!r} has no [plugin.config.{names[key]}] declaration"
            )
    return TelemetryAsset(
        consumer=names["consumer"],
        plugin=names["plugin"],
        spans_option=names["spans_option"],
        shadow_option=names["shadow_option"],
        spans_default=defaults["spans_default"],
        shadow_default=defaults["shadow_default"],
    )


def _load_marketplace(
    plugin: dict[str, object], plugin_name: str
) -> MarketplaceAsset | None:
    marketplace = plugin.get("marketplace")
    if not isinstance(marketplace, dict):
        return None
    name = str(marketplace.get("name") or plugin_name or "")
    if not name:
        return None
    owner = marketplace.get("owner")
    owner_name = owner_email = owner_url = ""
    if isinstance(owner, dict):
        owner_name = str(owner.get("name") or "")
        owner_email = str(owner.get("email") or "")
        owner_url = str(owner.get("url") or "")
    return MarketplaceAsset(
        name=name,
        owner_name=owner_name,
        owner_email=owner_email,
        owner_url=owner_url,
    )


_FRONTMATTER_RE = re.compile(
    r"---[ \t]*\r?\n(?:(.*?)\r?\n)?---[ \t]*(?:\r?\n|$)", re.DOTALL
)


def _split_frontmatter(text: str) -> tuple[str, str]:
    """Split a markdown asset source into (frontmatter, body).

    Shared by ``_load_agents``/``_parse_agent_markdown`` and ``_load_skills``
    so both asset kinds strip a source file's own ``---`` frontmatter block
    the same way before re-wrapping it in the exporter's own frontmatter
    (avoids doubled/malformed frontmatter on export).

    If ``text`` does not start with a ``---`` delimiter, or the delimiter is
    never closed, frontmatter is ``""`` and body is the original text
    unchanged.
    """
    # Delimiters are whole lines: a ``---`` inside a value (a description with
    # an em-dash run, say) must not end the block early.
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        return "", text
    return match.group(1) or "", text[match.end() :].lstrip("\n")


# Agent settings that cannot limit what an agent may do. Every other key is
# reported as a possible limit: a missed limit would widen an agent's access.
_HARMLESS_AGENT_KEYS = frozenset(
    {
        "name",
        "description",
        "model",
        "color",
        "effort",
        "version",
        "title",
        "author",
        "license",
    }
)


def _is_tool_list(value: object) -> bool:
    """True for a non-empty list of non-blank strings, the only shape ``tools`` carries."""
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, str) and item.strip() for item in value)
    )


def _unread_agent_limits(
    entry: dict[Any, Any], text: str, fm_tools: tuple[str, ...]
) -> tuple[str, ...]:
    """Settings of one agent that may limit it and that ``AgentAsset.tools`` does not carry.

    Fails closed: a key, a shape or a frontmatter block that is not understood
    counts as a limit. *fm_tools* is what the loader read from the file.
    """
    limits: list[str] = []
    for key, value in entry.items():
        if key == "tools":
            if not _is_tool_list(value):
                limits.append("tools (manifest)")
        elif key != "path" and norm_key(key) not in _HARMLESS_AGENT_KEYS:
            limits.append(f"{key} (manifest)")

    frontmatter, _body = _split_frontmatter(text)
    if not frontmatter:
        # A block the loader could not split off (a blank line or an invisible
        # character before it, or no closing delimiter) may still hold a limit.
        visible = "".join(c for c in text if c.isprintable() and not c.isspace())
        if _FRONTMATTER_RE.match(text) is None and visible.startswith("---"):
            limits.append("unreadable frontmatter")
        return tuple(limits)
    try:
        doc = yaml.safe_load(frontmatter)
    except Exception:  # an odd tag (``!!bool foo``) raises KeyError and the like
        return (*limits, "unreadable frontmatter")
    if doc is None:
        return tuple(limits)
    if not isinstance(doc, dict):
        return (*limits, "unreadable frontmatter")
    for key, value in doc.items():
        if key == "default_tools":
            if not _is_tool_list(value) or tuple(value) != fm_tools:
                limits.append("default_tools")
        elif not isinstance(key, str) or norm_key(key) not in _HARMLESS_AGENT_KEYS:
            limits.append(str(key))
    return tuple(limits)


def _parse_agent_markdown(text: str) -> tuple[tuple[str, ...], str]:
    """Return (default_tools, body_without_frontmatter)."""
    fm, body = _split_frontmatter(text)
    return _parse_default_tools(fm), body


def _parse_scalar_field(frontmatter: str, field: str) -> str:
    """Return a single-line ``field: value`` from a frontmatter block, or "".

    Handles an optionally quoted value; does not attempt list/multi-line
    values (use ``_parse_default_tools``-style parsing for those).
    """
    prefix = f"{field}:"
    for line in frontmatter.splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix):
            value = stripped[len(prefix) :].strip()
            return value.strip("'\"")
    return ""


def _parse_default_tools(frontmatter: str) -> tuple[str, ...]:
    tools: list[str] = []
    in_list = False
    for line in frontmatter.splitlines():
        stripped = line.strip()
        if stripped.startswith("default_tools:"):
            rest = stripped.split(":", 1)[1].strip()
            if rest.startswith("["):
                inner = rest.strip("[]")
                for part in inner.split(","):
                    token = part.strip().strip("'\"")
                    if token:
                        tools.append(token)
                in_list = False
            elif not rest:
                in_list = True
            else:
                token = rest.strip().strip("'\"")
                if token:
                    tools.append(token)
                in_list = False
        elif in_list and stripped.startswith("- "):
            tools.append(stripped[2:].strip().strip("'\""))
        elif in_list and stripped and not stripped.startswith("#"):
            in_list = False
    return tuple(tools)
