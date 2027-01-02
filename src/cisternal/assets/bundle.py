"""Asset bundle data model (spec §1).

All dataclasses are frozen + slotted for hashability and determinism.
Collections are tuples — never lists — so bundles are fully hashable.

AssetBundle.commands is always sorted by name.  Because the dataclass is
frozen, mutation after construction is prohibited.  Sorting is enforced at
construction time via ``object.__setattr__`` in ``__post_init__``.

Design note on sorting approach:
    PEP-557 frozen dataclasses disallow ``self.field = ...`` in __post_init__.
    The canonical escape hatch is ``object.__setattr__(self, "field", value)``,
    which bypasses the frozen guard during the constructor call.  We use this
    so that callers can pass commands in any order and always receive a
    canonically sorted bundle.  This is preferable to a classmethod constructor
    (AssetBundle.build) because it makes the sort invariant unconditional and
    invisible to callers — there is no "wrong" entry point that bypasses sorting.

Fields:
    BundleMetadata:
        name:        Human-readable bundle name (e.g. ``"cisternal"``).
        version:     SemVer string (e.g. ``"1.0.0"``).
        description: Optional description (default ``""``).

    CommandAsset:
        name:        Command name (must be unique within a bundle).
        description: First-paragraph docstring or ``None``.
        body:        Full command body (default ``""``).  Carried for M3.1;
                     NOT emitted in M3 (B1 resolution: names-only manifest).

    McpAsset:
        name:    MCP server identifier.
        command: Argv tuple for the server process.
        env:     Environment variable pairs ``((key, val), ...)``.

    SkillAsset / AgentAsset / HookSpecAsset:
        M3.1a manifest-loaded asset kinds (see rev2 buildable spec).

    AssetBundle:
        metadata:    BundleMetadata.
        commands:    Tuple of CommandAsset, sorted by name at construction.
        mcp_servers: MCP server entries.
        skills:      Tuple of SkillAsset, sorted by name at construction.
        agents:      Tuple of AgentAsset, sorted by name at construction.
        hook_specs:  Tuple of HookSpecAsset, sorted by (event, matcher, script).
        marketplace: Optional MarketplaceAsset (from [plugin.marketplace]).

    LoadReport:
        bundle:     Loaded AssetBundle.
        warnings:   Non-fatal load issues (missing files, parse degrade).
        conflicts:  Composite merge conflict messages.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class BundleMetadata:
    """Metadata header for an asset bundle."""

    name: str
    version: str
    description: str = ""


@dataclass(frozen=True, slots=True)
class CommandAsset:
    """A single command asset entry."""

    name: str
    description: str | None = None
    body: str = ""


@dataclass(frozen=True, slots=True)
class McpAsset:
    """A single MCP server entry.

    ``launch`` (``[plugin.mcp] launch``) says how the server starts on the
    machine that installs the plugin: ``"path"`` (default) runs ``command``
    as-is, so the tool must already be installed; ``"uvx"`` makes the plugin
    self-contained -- ``command`` runs via ``uvx --from <uvx_from> ...``, with
    ``{version}`` in ``uvx_from`` filled in from the bundle version (see
    :func:`cisternal.assets.launch.resolve_mcp_launch`). ``uvx_from`` defaults
    to ``<plugin>=={version}``; use e.g. ``"git+https://github.com/o/r@v{version}"``
    for a tool that is not on PyPI.
    """

    name: str
    command: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    launch: str = "path"
    uvx_from: str = ""


@dataclass(frozen=True, slots=True)
class SkillAsset:
    """A single skill asset entry.

    ``triggers`` is the legacy manifest ``[[plugin.skills]] triggers = [...]``
    list. Claude Code does not read a ``triggers`` key (verified against the
    2.1.302 frontmatter schema; unknown keys are ignored silently), so export
    no longer writes one: the phrases are folded into ``when_to_use`` (see
    ``effective_when_to_use``). New sources should set ``when_to_use``
    directly; ``triggers`` stays as a deprecated input so old manifests
    still load.

    ``resources`` carries sibling ``references/``, ``scripts/``, and
    ``assets/`` files found next to the manifest-declared SKILL.md, as
    ``(relative_path, content)`` pairs (e.g. ``("references/foo.md", "...")``).
    Previously an emitter wrote only the single SKILL.md body and silently
    dropped everything else in a skill's directory — a documented gap
    (myxcel's marketplace README, "sibling-file export limitation"). Text
    files only: a resource that fails UTF-8 decoding is skipped with a
    warning by the loader rather than raising, matching the rest of this
    module's fail-open convention.
    """

    name: str
    description: str = ""
    body: str = ""
    triggers: tuple[str, ...] = ()
    resources: tuple[tuple[str, str], ...] = ()
    # Claude Code SKILL.md frontmatter keys (docs: code.claude.com/docs/en/skills).
    # Defaults are the key's absent value, so a skill that sets none of them
    # exports byte-identically to before. Not modelled yet: ``hooks``,
    # ``background``, ``metadata`` (see the debt note in the research doc).
    when_to_use: str = ""
    paths: tuple[str, ...] = ()
    argument_hint: str = ""
    arguments: tuple[str, ...] = ()
    disable_model_invocation: bool = False
    user_invocable: bool = True
    allowed_tools: tuple[str, ...] = ()
    disallowed_tools: tuple[str, ...] = ()
    model: str = ""
    effort: str = ""
    context: str = ""
    agent: str = ""
    shell: str = ""
    license: str = ""
    compatibility: str = ""
    covers_families: tuple[str, ...] = ()
    distinctive_strings: tuple[str, ...] = ()

    @property
    def effective_when_to_use(self) -> str:
        """``when_to_use`` with legacy ``triggers`` folded in.

        Claude Code ignores a ``triggers`` key (unknown keys are dropped
        silently); only ``description`` + ``when_to_use`` drive model-invoked
        loading. Phrases a manifest still declares as ``triggers`` are
        therefore emitted as a trailing ``Triggers: a, b, c.`` sentence.
        """
        parts = [self.when_to_use.strip()] if self.when_to_use.strip() else []
        if self.triggers:
            parts.append("Triggers: " + ", ".join(self.triggers) + ".")
        return " ".join(parts)

    @property
    def listing_chars(self) -> int:
        """Length of the text Claude Code caps per skill-listing entry.

        Claude Code renders the entry as ``description - when_to_use``, so when
        both parts are non-empty the `` - `` separator (3 chars) counts too.
        """
        d = len(self.description)
        w = len(self.effective_when_to_use)
        if self.description and self.effective_when_to_use:
            return d + w + 3
        return d + w


@dataclass(frozen=True, slots=True)
class AgentAsset:
    """A single agent asset entry.

    ``tools`` is the allowlist the source declares (manifest first, then the
    agent file's ``tools`` or ``default_tools``). ``no_tools`` is set when the
    agent file declares an empty ``tools`` list. ``disallowed_tools`` and
    ``permission_mode`` are the source's denial and permission settings.

    ``unread_limits`` names settings that may limit the agent and could not be
    read (a malformed value, unreadable frontmatter). ``reported_settings``
    names what the bundle does not apply and cannot call a limit (an unknown
    key, an empty list that was ignored, a snapshot from before limits were
    recorded): an exporter prints them and keeps the agent, except Antigravity,
    which leaves it out.

    An exporter that cannot apply a limit leaves the agent out, and says so,
    instead of exporting it with wider access.
    """

    name: str
    description: str = ""
    tools: tuple[str, ...] = ()
    model: str | None = None
    body: str = ""
    unread_limits: tuple[str, ...] = ()
    no_tools: bool = False
    disallowed_tools: tuple[str, ...] = ()
    permission_mode: str = ""
    reported_settings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HookSpecAsset:
    """A hook specification asset entry.

    ``content`` (M13.2) is the hook script's body, populated only when the
    manifest entry sets a ``path`` key (mirrors ``SkillAsset``/``AgentAsset``
    loading). Empty by default — most surfaces (claude/cursor/copilot)
    ignore it and treat ``script`` as a literal command string, matching
    prior behavior exactly. Antigravity is the one surface that uses
    ``content`` when present, to bundle a self-contained ``scripts/<script>``
    file rather than referencing an external path.

    ``resources`` (#6859) are ``(file name, content)`` pairs for files a hook
    script needs beside it (e.g. a sourced helper). They are bundled only
    together with a non-empty ``content``. Claude (legacy path) writes them to
    ``hooks/scripts/<name>``; Antigravity writes them next to the script.
    """

    event: str
    matcher: str
    script: str
    tier: str = ""
    surfaces: tuple[str, ...] = ()
    content: str = ""
    resources: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class MarketplaceAsset:
    """Local Claude Code marketplace metadata for self-installing a plugin.

    When present on a bundle, ``ClaudeEmitter`` renders a
    ``.claude-plugin/marketplace.json`` alongside the plugin bundle, listing
    the plugin itself via ``source: "./"`` — a single-repo, self-contained
    marketplace+plugin pair, installable via ``cisternal assets install``.
    """

    name: str
    owner_name: str = ""
    owner_email: str = ""
    owner_url: str = ""


@dataclass(frozen=True, slots=True)
class TelemetryAsset:
    """How a consumer's telemetry is controlled (``[plugin.telemetry]``; spec 261116_telemetry-config-layers).

    Names the consumer, the plugin it ships as, the two user options that control it (``spans_option``
    and ``shadow_option``, declared in ``config_options``) and the shipped defaults. The defaults are
    documentation here: the resolver reads them from the consumer's registration, not from this record.
    """

    consumer: str
    plugin: str
    spans_option: str
    shadow_option: str
    spans_default: bool = False
    shadow_default: bool = False


@dataclass(frozen=True, slots=True)
class ConfigOptionAsset:
    """One user-configurable plugin option (``[plugin.config.<key>]``).

    Rendered by ``ClaudeEmitter`` as an entry of ``plugin.json`` ``userConfig``. ``options`` is the
    picker's allowed values for a ``string`` option (Claude Code 2.1.271 or newer); ``default`` is
    omitted from the render when None. A declared default is saved or substituted as if the user had
    chosen it, so options that must mean "no opinion" use a ``string`` picker whose default is
    ``inherit`` rather than a boolean.
    """

    key: str
    type: str = "string"
    title: str = ""
    description: str = ""
    options: tuple[str, ...] = ()
    default: str | bool | int | float | None = None


@dataclass(frozen=True, slots=True)
class AssetBundle:
    """Complete asset bundle with canonical sort invariants at construction.

    Design note: sorting is enforced via ``object.__setattr__`` in
    ``__post_init__`` rather than via a classmethod constructor.  See module
    docstring for rationale.
    """

    metadata: BundleMetadata
    commands: tuple[CommandAsset, ...] = ()
    mcp_servers: tuple[McpAsset, ...] = ()
    skills: tuple[SkillAsset, ...] = ()
    agents: tuple[AgentAsset, ...] = ()
    hook_specs: tuple[HookSpecAsset, ...] = ()
    marketplace: MarketplaceAsset | None = None
    families: dict[str, tuple[str, ...]] = field(default_factory=dict, hash=False)
    verbs: dict[str, Any] = field(default_factory=dict, hash=False)
    telemetry: TelemetryAsset | None = None
    config_options: tuple[ConfigOptionAsset, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "config_options",
            tuple(sorted(self.config_options, key=lambda o: o.key)),
        )
        object.__setattr__(
            self,
            "commands",
            tuple(sorted(self.commands, key=lambda c: c.name)),
        )
        object.__setattr__(
            self,
            "skills",
            tuple(sorted(self.skills, key=lambda s: s.name)),
        )
        object.__setattr__(
            self,
            "agents",
            tuple(sorted(self.agents, key=lambda a: a.name)),
        )
        object.__setattr__(
            self,
            "hook_specs",
            tuple(
                sorted(
                    self.hook_specs,
                    key=lambda h: (h.event, h.matcher, h.script),
                )
            ),
        )
        if self.families:
            object.__setattr__(
                self,
                "families",
                {
                    str(k): tuple(str(x) for x in v)
                    for k, v in sorted(self.families.items())
                },
            )


@dataclass(frozen=True, slots=True)
class LoadReport:
    """Result of an AssetSource load (never-raise convention on load itself)."""

    bundle: AssetBundle
    warnings: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    advisories: tuple[str, ...] = ()
