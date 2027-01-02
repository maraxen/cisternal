"""Manifest-driven asset source (M3.1a spec L4, L12)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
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
        text = _read_text(root / rel, warnings, f"agent {name!r}")
        if text is None:
            # No body, so the agent is never exported; its manifest settings still show.
            settings = _read_agent_settings(entry, "")
            agents.append(
                AgentAsset(
                    name=name,
                    tools=settings.tools,
                    unread_limits=settings.unread,
                    reported_settings=settings.reported,
                )
            )
            continue

        _fm, body = _split_frontmatter(text)
        settings = _read_agent_settings(entry, text)
        desc = str(entry.get("description") or "") or None
        agents.append(
            AgentAsset(
                name=name,
                description=desc or "",
                tools=settings.tools,
                body=body,
                unread_limits=settings.unread,
                no_tools=settings.no_tools,
                disallowed_tools=settings.disallowed_tools,
                permission_mode=settings.permission_mode,
                reported_settings=settings.reported,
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



# The limit settings the loader reads, spelled as Claude Code spells them.
_LIMIT_KEYS = ("tools", "default_tools", "disallowedTools", "permissionMode")
# Sentinel: the frontmatter could not be parsed as YAML.
_UNPARSED = object()


@dataclass(frozen=True, slots=True)
class _AgentSettings:
    """What one agent's manifest entry and file declare (debt 4796)."""

    tools: tuple[str, ...]
    no_tools: bool
    disallowed_tools: tuple[str, ...]
    permission_mode: str
    unread: tuple[str, ...]
    reported: tuple[str, ...]


def _limit_key(key: object) -> str | None:
    """The limit setting *key* spells, in any case, with or without ``-``/``_``; else None."""
    if not isinstance(key, str):
        return None
    squashed = key.replace("-", "").replace("_", "").lower()
    return next((k for k in _LIMIT_KEYS if k.replace("_", "").lower() == squashed), None)


def _split_tool_text(text: str) -> list[str]:
    """Split a comma-separated tool string; commas inside parentheses do not split."""
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for char in text:
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    parts.append("".join(current).strip())
    return parts


def _tool_value(value: object) -> tuple[str, ...] | None:
    """Tool names from a YAML string or a list of strings; ``()`` when empty; None for any other shape."""
    if isinstance(value, str):
        if not value.strip():
            return ()
        names = _split_tool_text(value)
    elif isinstance(value, list) and all(isinstance(item, str) for item in value):
        names = [str(item).strip() for item in value]
        if not names:
            return ()
    else:
        return None
    if any(not name for name in names):
        return None
    return tuple(names)


def _is_empty_value(value: object) -> bool:
    return value == [] or (isinstance(value, str) and not value.strip())


def _read_agent_settings(entry: dict[Any, Any], text: str) -> _AgentSettings:
    """Read an agent's limit settings from its manifest entry and its file (manifest wins).

    Fails closed. A known limit setting whose value cannot be read goes to
    ``unread``: the exporters leave such an agent out. An unknown key, or an
    empty list that has no effect, goes to ``reported``: the exporters print it
    and keep the agent, as they always have. ``tools`` and ``default_tools``
    are the allowlist; the file's empty ``tools: []`` sets ``no_tools``.
    """
    unread: list[str] = []
    reported: list[str] = []

    manifest: dict[str, Any] = {}
    for key, value in entry.items():
        if key in ("name", "path", "description") or norm_key(str(key)) in _HARMLESS_AGENT_KEYS:
            continue
        canon = _limit_key(key)
        if canon is None:
            reported.append(f"{key} (manifest) is not a setting cisternal reads")
        elif canon != key:
            unread.append(f"{key} (manifest)")
        elif canon == "permissionMode":
            if isinstance(value, str) and value.strip():
                manifest[canon] = value.strip()
            else:
                unread.append(f"{key} (manifest)")
        elif _is_empty_value(value):
            shown, what = ("[]", "an empty list") if value == [] else ('""', "empty text")
            reported.append(f"{key} = {shown} in the manifest ({what}, ignored)")
        else:
            parsed = _tool_value(value)
            if parsed is None or parsed == ():
                unread.append(f"{key} (manifest)")
            else:
                manifest[canon] = parsed

    file_values: dict[str, Any] = {}
    frontmatter, _body = _split_frontmatter(text)
    if not frontmatter:
        # A block the loader could not split off (a blank line or an invisible
        # character before it, or no closing delimiter) may still hold a limit.
        visible = "".join(c for c in text if c.isprintable() and not c.isspace())
        if _FRONTMATTER_RE.match(text) is None and visible.startswith("---"):
            # Up to the closing line if there is one, else the whole text.
            rest = text[text.index("---") :].lstrip("-") if "---" in text else text
            _unreadable_block(re.split(r"(?m)^---[ \t]*\r?$", rest)[0], unread, reported)
    else:
        try:
            doc = yaml.safe_load(frontmatter)
        except Exception:  # an odd tag (``!!bool foo``) raises KeyError and the like
            doc = _UNPARSED
        if doc is _UNPARSED or (doc is not None and not isinstance(doc, dict)):
            _unreadable_block(frontmatter, unread, reported)
        elif doc:
            file_values = _read_file_limits(doc, unread, reported)
            unread.extend(_ambiguous_limit_keys(frontmatter))

    file_tools = file_values.get("tools")
    file_default = file_values.get("default_tools")
    if file_tools is not None and file_default is not None and file_tools != file_default:
        unread.append("default_tools (disagrees with tools)")
    if "tools" in manifest and manifest.get("default_tools", manifest["tools"]) != manifest["tools"]:
        unread.append("default_tools (manifest; disagrees with tools)")

    tools_source = manifest.get("tools") or manifest.get("default_tools")
    if tools_source is None:
        tools_source = file_tools or file_default or ()
    no_tools = (
        "tools" not in manifest and "default_tools" not in manifest
        and file_tools == () and not tools_source
    )
    disallowed = manifest.get("disallowedTools")
    if disallowed is None:
        disallowed = file_values.get("disallowedTools", ())
    # The manifest wins, but not in silence when it allows more than the file does.
    own_tools = file_tools if file_tools is not None else file_default
    if own_tools is not None and not set(tools_source) <= set(own_tools):
        reported.append(f"the file's tools ({', '.join(own_tools) or 'none'}), replaced by the manifest's")
    own_denied = file_values.get("disallowedTools", ())
    if not set(own_denied) <= set(disallowed):
        reported.append(f"the file's disallowedTools ({', '.join(own_denied)}), replaced by the manifest's")
    permission = manifest.get("permissionMode") or file_values.get("permissionMode", "")
    return _AgentSettings(
        tools=tuple(tools_source),
        no_tools=no_tools,
        disallowed_tools=tuple(disallowed),
        permission_mode=str(permission),
        unread=tuple(unread),
        reported=tuple(reported),
    )


# An explicit key ("? tools") or an alias used as a key ("*t : x") hides the name.
_HIDDEN_KEY_RE = re.compile(r"^\s*(?:-\s+)*\?\s|\*[\w-]+\s+:")


def _may_hold_limit(text: str) -> bool:
    """True when a name before a colon could be a limit setting. Prose about tools is not one."""
    for line in text.splitlines():
        if _HIDDEN_KEY_RE.search(line):
            return True
        for before in line.split(":")[:-1]:
            name = "".join(c for c in before if c.isalnum()).lower()
            if name.endswith(("tools", "permissionmode")):
                return True
            if "\\" in before and before.rstrip().endswith('"'):  # a quoted name with an escape
                return True
    return False


def _unreadable_block(text: str, unread: list[str], reported: list[str]) -> None:
    """File a block that cannot be read under ``unread`` if it may hold a limit, else ``reported``."""
    if _may_hold_limit(text):
        unread.append("unreadable frontmatter")
    else:
        reported.append("frontmatter that could not be read (no tool or permission setting seen in it)")


def _ambiguous_limit_keys(frontmatter: str) -> list[str]:
    """Limit settings given twice, or merged in with ``<<``: YAML would keep one without a word."""
    node = yaml.compose(frontmatter, Loader=yaml.SafeLoader)
    if not isinstance(node, yaml.MappingNode):
        return []
    seen: set[str] = set()
    found: list[str] = []
    for key_node, _value in node.value:
        if key_node.value == "<<":
            found.append("a merged block (<<)")
            continue
        canon = _limit_key(key_node.value)
        if canon in seen:
            found.append(f"{canon} (given twice)")
        elif canon is not None:
            seen.add(canon)
    return found


def _read_file_limits(
    doc: dict[Any, Any], unread: list[str], reported: list[str]
) -> dict[str, Any]:
    """The limit settings in an agent file's frontmatter, as parsed values."""
    values: dict[str, Any] = {}
    for key, value in doc.items():
        if not isinstance(key, str):
            reported.append(f"{key} is not a setting cisternal reads")
            continue
        if norm_key(key) in _HARMLESS_AGENT_KEYS:
            continue
        canon = _limit_key(key)
        if canon is None:
            reported.append(f"{key} is not a setting cisternal reads")
        elif canon != key:
            unread.append(key)
        elif canon == "permissionMode":
            if isinstance(value, str) and value.strip():
                values[canon] = value.strip()
            else:
                unread.append(canon)
        elif canon == "disallowedTools" and _is_empty_value(value):
            reported.append("disallowedTools: [] (an empty list, ignored)")
        elif canon == "tools" and _is_empty_value(value):
            values["tools"] = ()
        else:
            parsed = _tool_value(value)
            if parsed is None or (parsed == () and canon != "disallowedTools"):
                unread.append(canon)
            else:
                values[canon] = parsed
    return values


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


