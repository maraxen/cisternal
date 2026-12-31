"""Mountable ``plugin`` sub-app: ``<tool> plugin install|update|export|info``.

A tool that depends on cisternal mounts this into its own CLI, so its users
install the tool's agent plugin through the tool itself::

    # bathos/cli.py
    from cisternal.plugin import PluginSpec, plugin_app

    app.command(plugin_app(PluginSpec(name="bathos", package="bathos")))

    $ bth plugin install claude      # publish + register + install in Claude Code
    $ bth plugin update claude       # republish + update the installed plugin
    $ bth plugin install antigravity # emit + `agy plugin install <dir>`
    $ bth plugin export cursor --out ./dist/cursor   # direct surface export
    $ bth plugin info                # where the bundle and marketplace resolve from

Nothing here needs the ``cisternal`` CLI on PATH or the tool's source
checkout: the bundle comes from the first of

1. ``--manifest PATH`` (explicit);
2. the tool's source checkout -- a ``.praxia/manifest.toml`` at or above the
   imported package whose ``[plugin].name`` matches (editable installs);
3. the packaged snapshot ``<package>/<spec.snapshot>`` (wheel installs),
   written by ``cisternal assets snapshot`` and shipped as package data.

Fastmcp-free, like ``cisternal.cli``: importing this module never imports
fastmcp. ``PluginSpec.imports`` (if any) are imported only when a command runs.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.resources
import importlib.util
import json
import logging
import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, NoReturn

import cyclopts

from cisternal.assets.bundle import AssetBundle, BundleMetadata, LoadReport

if TYPE_CHECKING:
    from cisternal.plugin.shared import InstalledPlugin

_log = logging.getLogger("cisternal.plugin")

# Surfaces `plugin install`/`update` can drive end to end. Every emitter
# surface can still be exported with `plugin export`.
INSTALLABLE_SURFACES = ("claude", "antigravity")


@dataclass(frozen=True)
class PostInstallContext:
    """Context passed to ``PluginSpec.post_install`` after ``install`` or ``update``.

    surface:           target surface (e.g. ``"claude"``, ``"antigravity"``).
    scope:             install scope (e.g. ``"user"``, ``"project"``, ``"local"``).
    dry_run:           True when running under ``--dry-run`` (must not mutate disk).
    require_installed: True for ``plugin update``, False for ``plugin install``.
    spec:              the :class:`PluginSpec` whose sub-app ran.
    """

    surface: str
    scope: str
    dry_run: bool
    require_installed: bool
    spec: PluginSpec


@dataclass(frozen=True)
class PluginSpec:
    """How a tool's plugin bundle is found, named and versioned.

    name:         plugin name (Claude plugin id is ``<name>@<marketplace>``).
    package:      importable package that owns the plugin; anchors the
                  source-checkout search and the packaged snapshot.
    registry:     cisternal tool-registry partition whose commands merge in.
    imports:      modules imported before loading, for ``@cisternal.tool``
                  registration side effects (only matters for surfaces that
                  emit commands; claude does not).
    snapshot:     package-relative path of the packaged bundle snapshot.
    manifest:     checkout-root-relative manifest path.
    distribution: dist name for the version (default: ``package``).
    version:      fixed version (default: installed dist version, else manifest's).
    description:  override the manifest's description.
    cli:          the command users type for this tool (e.g. ``"bth"``), used in
                  ``update-all``'s pointer back to the tool (default: ``argv[0]``).
    post_install: optional callback invoked after ``plugin install`` / ``update``
                  completes (or on ``--dry-run`` right before returning), receiving
                  a :class:`PostInstallContext`.
    """

    name: str
    package: str
    registry: str = "default"
    imports: tuple[str, ...] = ()
    snapshot: str = "agent_plugin.json"
    manifest: str = ".praxia/manifest.toml"
    distribution: str | None = None
    version: str | None = None
    description: str | None = None
    cli: str | None = None
    post_install: Callable[[PostInstallContext], None] | None = field(
        default=None, repr=False, compare=False
    )

    def update_command(self, subapp: str = "plugin") -> str:
        prog = self.cli
        if not prog:
            argv0 = Path(sys.argv[0]).name
            # `python -m pkg` gives __main__.py; a script path ends in .py.
            prog = argv0 if argv0 and not argv0.endswith(".py") else f"python -m {self.package}"
        return f"{prog} {subapp} update claude"


@dataclass(frozen=True)
class BundleSource:
    kind: str  # "manifest" (explicit), "checkout", or "snapshot"
    path: Path
    record: dict[str, Any] = field(default_factory=dict)

    def describe(self) -> str:
        return f"{self.kind}: {self.path}"


class PluginError(Exception):
    """A user-facing failure; the CLI prints it and exits 1."""


# ---------------------------------------------------------------------------
# Locating and loading the bundle
# ---------------------------------------------------------------------------


def _package_dir(package: str) -> Path | None:
    spec = importlib.util.find_spec(package)
    if spec is None or not spec.submodule_search_locations:
        return None
    return Path(next(iter(spec.submodule_search_locations))).resolve()


def _manifest_plugin_name(path: Path) -> str | None:
    try:
        plugin = tomllib.loads(path.read_text(encoding="utf-8")).get("plugin")
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return str(plugin.get("name") or "") if isinstance(plugin, dict) else None


def _is_editable_install(spec: PluginSpec) -> bool | None:
    """PEP 610: True/False from the dist's ``direct_url.json``; None without metadata."""
    try:
        dist = importlib.metadata.distribution(spec.distribution or spec.package)
    except importlib.metadata.PackageNotFoundError:
        return None
    raw = dist.read_text("direct_url.json")
    if raw is None:
        return False  # installed from an index: a regular, non-editable install
    try:
        return bool(json.loads(raw).get("dir_info", {}).get("editable", False))
    except (ValueError, AttributeError):
        return False


def find_checkout_manifest(spec: PluginSpec) -> Path | None:
    """The tool's own manifest when the package is imported from a source checkout.

    Searches only for an editable install (PEP 610 ``direct_url.json``); a
    package with no dist metadata at all (bare ``PYTHONPATH``/``src`` on the
    path) is treated as a checkout unless it sits under ``site-packages`` or
    ``dist-packages``. Only a manifest whose ``[plugin].name`` is this plugin's
    is accepted, so a tree nested in some *other* project never picks up that
    project's manifest.
    """
    pkg_dir = _package_dir(spec.package)
    if pkg_dir is None:
        return None
    editable = _is_editable_install(spec)
    if editable is False:
        return None
    if editable is None and {"site-packages", "dist-packages"} & set(pkg_dir.parts):
        return None
    for directory in pkg_dir.parents:
        candidate = directory / spec.manifest
        if candidate.is_file() and _manifest_plugin_name(candidate) == spec.name:
            return candidate
    return None


def locate_bundle(spec: PluginSpec, *, manifest: Path | None = None) -> BundleSource:
    """Which bundle source wins (see module docstring). Raises :class:`PluginError`."""
    if manifest is not None:
        path = manifest.expanduser().resolve()
        if not path.is_file():
            raise PluginError(f"manifest not found: {path}")
        return BundleSource("manifest", path, {"manifest": str(path), "registry": spec.registry})

    checkout = find_checkout_manifest(spec)
    if checkout is not None:
        return BundleSource(
            "checkout", checkout, {"manifest": str(checkout), "registry": spec.registry}
        )

    try:
        resource = importlib.resources.files(spec.package).joinpath(spec.snapshot)
        found = resource.is_file()
    except (ModuleNotFoundError, TypeError):
        found = False
    if found:
        return BundleSource(
            "snapshot",
            Path(str(resource)),
            {"package": spec.package, "snapshot": spec.snapshot, "registry": spec.registry},
        )

    raise PluginError(
        f"no plugin bundle for {spec.name!r}: no --manifest, no {spec.manifest} in a "
        f"source checkout of {spec.package!r}, and no packaged snapshot "
        f"{spec.package}/{spec.snapshot} (build it with `cisternal assets snapshot`)"
    )


def _resolve_version(spec: PluginSpec, fallback: str) -> str:
    if spec.version:
        return spec.version
    try:
        return importlib.metadata.version(spec.distribution or spec.package)
    except importlib.metadata.PackageNotFoundError:
        return fallback


def load_bundle(
    spec: PluginSpec, *, manifest: Path | None = None
) -> tuple[AssetBundle, BundleSource]:
    """Load the plugin bundle, merged with the registry. Raises :class:`PluginError`.

    Unlike ``load_asset_report`` (never-raise), any warning or conflict is a
    failure here: a warning almost always means an asset silently dropped out
    of the bundle about to be installed.
    """
    from cisternal.assets.composite import merge_registry  # noqa: PLC0415
    from cisternal.assets.manifest import ManifestAssetSource  # noqa: PLC0415
    from cisternal.assets.snapshot import loads_snapshot  # noqa: PLC0415

    for module in spec.imports:
        try:
            importlib.import_module(module)
        except Exception as exc:
            raise PluginError(f"could not import {module!r}: {exc}") from exc

    source = locate_bundle(spec, manifest=manifest)
    if source.kind == "snapshot":
        try:
            base = LoadReport(bundle=loads_snapshot(source.path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise PluginError(f"{source.path}: {exc}") from exc
    else:
        base = ManifestAssetSource(source.path).load()

    meta = base.bundle.metadata
    metadata = BundleMetadata(
        name=spec.name,
        version=_resolve_version(spec, meta.version),
        description=spec.description if spec.description is not None else meta.description,
    )
    report = merge_registry(base, spec.registry, metadata=metadata)
    if report.warnings or report.conflicts:
        raise PluginError(
            f"bundle from {source.describe()} has problems -- "
            f"warnings: {list(report.warnings)}; conflicts: {list(report.conflicts)}"
        )
    return report.bundle, source


# ---------------------------------------------------------------------------
# Claude Code installer
# ---------------------------------------------------------------------------


def _cli(argv: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(argv, capture_output=True, text=True)
    except OSError as exc:
        raise PluginError(f"could not run {argv[0]!r}: {exc}") from exc


def _check(result: subprocess.CompletedProcess[str], what: str) -> None:
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise PluginError(f"`{what}` failed (exit {result.returncode}): {detail}")


def _registered_marketplaces(claude_bin: str) -> dict[str, dict[str, Any]]:
    """``{name: entry}`` from ``claude plugin marketplace list --json``."""
    result = _cli([claude_bin, "plugin", "marketplace", "list", "--json"])
    _check(result, "claude plugin marketplace list --json")
    try:
        return {m["name"]: m for m in json.loads(result.stdout)}
    except (ValueError, KeyError, TypeError) as exc:
        raise PluginError(f"could not parse `claude plugin marketplace list --json`: {exc}") from exc


def _marketplace_is_registered(root: Path, name: str, *, claude_bin: str) -> bool:
    """Whether *name* is already registered as *root*. Raises on any other registration.

    Only a ``directory`` marketplace at *root* counts: a same-named one from a
    remote repo (no local ``path``) or another directory would make
    ``plugin install <tool>@<name>`` install from there, silently ignoring the
    bundle just published into *root*.
    """
    entry = _registered_marketplaces(claude_bin).get(name)
    if entry is None:
        return False
    local = entry.get("path") if entry.get("source") == "directory" else None
    if local is None or Path(local).expanduser().resolve() != root:
        where = local or entry.get("repo") or entry.get("url") or entry.get("source") or "elsewhere"
        raise PluginError(
            f"Claude Code already has a marketplace named {name!r} ({where}), not {root}; "
            f"remove it (`{claude_bin} plugin marketplace remove {name}`) or point "
            "--marketplace at the directory it uses"
        )
    return True


def _target_marketplace_name(root: Path) -> str:
    """The name *root* has (or will get on first publish)."""
    from cisternal.export.marketplace import DEFAULT_MARKETPLACE_NAME  # noqa: PLC0415
    from cisternal.plugin.shared import marketplace_name  # noqa: PLC0415

    if (root / ".claude-plugin" / "marketplace.json").is_file():
        return marketplace_name(root)
    return DEFAULT_MARKETPLACE_NAME


def _smoke_check_claude_bundle(bundle: AssetBundle) -> None:
    """Validate bundled Claude hooks on a staging directory before publishing."""
    if not bundle.hook_specs:
        return
    from cisternal.export.claude import ClaudeEmitter  # noqa: PLC0415
    from cisternal.export.hook_smoke import stage_and_smoke_check  # noqa: PLC0415

    problems = stage_and_smoke_check(ClaudeEmitter().emit(bundle), "claude")
    if problems:
        raise PluginError(
            "refusing to publish claude plugin with failing hook(s): " + "; ".join(problems)
        )


@dataclass(frozen=True)
class _ClaudePreflight:
    marketplace_name: str
    plugin_id: str
    registered: bool
    installs: list[InstalledPlugin]


def _claude_preflight(
    bundle: AssetBundle,
    marketplace: Path,
    *,
    scope: str,
    claude_bin: str,
    require_installed: bool,
) -> _ClaudePreflight:
    """The read-only checks run before any Claude Code write.

    Shared by ``claude_install`` and the update dry run, so both refuse the
    same way. Only listing commands run; every refusal raises PluginError.
    """
    from cisternal.plugin.shared import installed_entries  # noqa: PLC0415

    mkt_name = _target_marketplace_name(marketplace)
    plugin_id = f"{bundle.metadata.name}@{mkt_name}"
    registered = _marketplace_is_registered(marketplace, mkt_name, claude_bin=claude_bin)
    entries = installed_entries(claude_bin)
    if entries is None:
        raise PluginError("could not list installed Claude Code plugins (see above)")
    installs = [e for e in entries if e.id == plugin_id]
    if not require_installed:
        installs = [e for e in installs if e.scope == scope]
    if require_installed and not installs:
        raise PluginError(f"{plugin_id} is not installed; run `plugin install claude` first")
    return _ClaudePreflight(mkt_name, plugin_id, registered, installs)


def _claude_update_lines(bundle: AssetBundle, pre: _ClaudePreflight) -> list[str]:
    """What `update` would print for the installs in *pre*, without writing anything."""
    from cisternal.plugin.shared import versioned_claude_bundle  # noqa: PLC0415

    target = versioned_claude_bundle(bundle)[0].metadata.version
    stale = [e for e in pre.installs if e.version != target]
    if not stale:
        return [f"{pre.plugin_id} is already up to date ({target})"]
    return [
        f"would update {pre.plugin_id} (scope={e.scope}, installed {e.version} -> {target})"
        for e in stale
    ]


def claude_install(
    bundle: AssetBundle,
    record: dict[str, Any],
    *,
    marketplace: Path,
    scope: str,
    claude_bin: str,
    require_installed: bool,
    prune_shadowed: bool = False,
    _smoke_checked: bool = False,
) -> None:
    """Install or update in Claude Code via the shared marketplace.

    ``install`` (``require_installed=False``) targets exactly *scope*: it
    updates an install at that scope, or installs there -- an install at some
    other scope is neither touched nor mistaken for this one. ``update``
    (``require_installed=True``) updates every stale install, whatever its scope.

    Every refusal (a conflicting marketplace registration, ``update`` with
    nothing installed, an unreadable listing) is checked before anything is
    written, so a failing command leaves the marketplace untouched.
    """
    from cisternal.plugin.shared import (  # noqa: PLC0415
        handle_shadowed,
        publish_bundle,
    )

    pre = _claude_preflight(
        bundle, marketplace, scope=scope, claude_bin=claude_bin, require_installed=require_installed
    )
    mkt_name, plugin_id, installs = pre.marketplace_name, pre.plugin_id, pre.installs

    if not _smoke_checked:
        _smoke_check_claude_bundle(bundle)
    result = publish_bundle(
        bundle,
        marketplace=marketplace,
        source=record,
        _smoke_checked=True,
    )
    print(f"published {result.name}@{result.version} -> {result.out}")
    handle_shadowed([result], prune=prune_shadowed)
    if not pre.registered:
        _check(
            _cli([claude_bin, "plugin", "marketplace", "add", str(marketplace)]),
            f"claude plugin marketplace add {marketplace}",
        )
        print(f"claude: registered marketplace {mkt_name} -> {marketplace}")

    if not installs:
        _check(
            _cli([claude_bin, "plugin", "install", plugin_id, "--scope", scope]),
            f"claude plugin install {plugin_id} --scope {scope}",
        )
        print(f"installed {plugin_id} (scope={scope}); restart Claude Code to load it")
        return

    stale = [e for e in installs if e.version != result.version]
    if not stale:
        print(f"{plugin_id} is already up to date ({result.version})")
        return
    _check(
        _cli([claude_bin, "plugin", "marketplace", "update", mkt_name]),
        f"claude plugin marketplace update {mkt_name}",
    )
    # Update each stale install at the scope it was installed at. A
    # project/local install belonging to another project can fail from this
    # cwd; report it rather than abort the others.
    failures: list[str] = []
    for e in stale:
        argv = [claude_bin, "plugin", "update", plugin_id]
        if e.scope:
            argv += ["--scope", e.scope]
        upd = _cli(argv)
        if upd.returncode != 0:
            failures.append(f"scope={e.scope}: {(upd.stderr or upd.stdout).strip()}")
        else:
            print(f"{plugin_id} (scope={e.scope}): {e.version} -> {result.version}")
    if failures:
        raise PluginError(f"`claude plugin update {plugin_id}` failed for " + "; ".join(failures))
    print("restart Claude Code to load it")


# ---------------------------------------------------------------------------
# Antigravity installer
# ---------------------------------------------------------------------------


def _antigravity_installed(agy_bin: str) -> set[str]:
    """Plugin names from ``agy plugin list --json``."""
    result = _cli([agy_bin, "plugin", "list", "--json"])
    _check(result, "agy plugin list --json")
    try:
        return {p["name"] for p in json.loads(result.stdout or "[]")}
    except (ValueError, KeyError, TypeError) as exc:
        raise PluginError(f"could not parse `agy plugin list --json`: {exc}") from exc


def _antigravity_check(name: str, *, agy_bin: str, require_installed: bool) -> None:
    """Refuse `update` when *name* is not installed. Lists only; shared with the dry run."""
    if require_installed and name not in _antigravity_installed(agy_bin):
        raise PluginError(
            f"{name} is not installed in Antigravity; run `plugin install antigravity` first"
        )


def _agy_home() -> Path:
    """The Antigravity home that agy reads: ``~/.gemini``."""
    return Path.home() / ".gemini"


def _report_antigravity_clashes(bundle: AssetBundle, home: Path) -> None:
    """Print what the bundle shares with the Antigravity home; refuse on a duplicate MCP name.

    Called by the real install and by the dry run, before anything is written,
    so both print the same findings and exit the same way.
    """
    from cisternal.plugin.shared import antigravity_clashes  # noqa: PLC0415

    report = antigravity_clashes(bundle, home)
    for clash in report.mcp:
        print(
            f"refused: MCP server {clash.name!r} is already declared in {clash.where}; "
            "agy fails to start when two servers share a name. Remove it from that file "
            "or rename the server in this bundle, then run the install again."
        )
    for clash in report.other:
        print(
            f"note: {clash.kind} {clash.name!r} is already in {clash.where}; "
            "the install continues and the plugin's copy is added alongside it"
        )
    for path in report.unknown:
        print(f"unknown: could not read {path}; name clashes in it are not checked")
    if report.mcp:
        raise PluginError(
            f"{len(report.mcp)} duplicate MCP server name(s) in the Antigravity home; "
            "nothing was written"
        )


def _report_antigravity_skips(bundle: AssetBundle) -> None:
    """Print what the Antigravity export leaves out or keeps as written, one line each."""
    from cisternal.export.antigravity import (  # noqa: PLC0415
        antigravity_agent_skips,
        antigravity_env_notes,
    )

    for agent_name, reason in antigravity_agent_skips(bundle):
        print(f"left out agent {agent_name} (not exported to Antigravity): {reason}")
    for note in antigravity_env_notes(bundle):
        print(note)


def antigravity_install(
    bundle: AssetBundle,
    *,
    agy_bin: str,
    require_installed: bool,
    home: Path | None = None,
) -> None:
    """Install or update in Antigravity via ``agy plugin install <dir>``.

    ``agy`` copies the directory into ``~/.gemini/config/plugins/<name>/``,
    replacing any previous copy wholesale (files dropped from the bundle go
    too), so install and update are the same operation. Antigravity plugins
    carry no version, so there is no up-to-date short-circuit: every run
    reinstalls. ``update`` (``require_installed=True``) refuses, before
    writing anything, when the plugin is not already installed.
    """
    import tempfile  # noqa: PLC0415

    from cisternal.export.antigravity import AntigravityEmitter  # noqa: PLC0415
    from cisternal.export.hook_smoke import stage_and_smoke_check  # noqa: PLC0415
    from cisternal.export.write import write_bundle  # noqa: PLC0415

    name = bundle.metadata.name
    _antigravity_check(name, agy_bin=agy_bin, require_installed=require_installed)
    _report_antigravity_clashes(bundle, home if home is not None else _agy_home())
    _report_antigravity_skips(bundle)
    emitted = AntigravityEmitter().emit(bundle)
    problems = stage_and_smoke_check(emitted, "antigravity")
    if problems:
        raise PluginError(
            "refusing to install antigravity plugin with failing hook(s): " + "; ".join(problems)
        )
    with tempfile.TemporaryDirectory(prefix="cisternal-agy-") as tmp:
        staged = Path(tmp) / name
        write_bundle(emitted, staged)
        missing = [rel for rel in sorted(emitted) if not (staged / rel).is_file()]
        if missing:
            raise PluginError(
                f"bundle write to {staged} incomplete (missing {', '.join(missing)})"
            )
        _check(_cli([agy_bin, "plugin", "install", str(staged)]), f"agy plugin install {staged}")
    print(f"installed {name}@{bundle.metadata.version} in Antigravity; restart Antigravity to load it")


# ---------------------------------------------------------------------------
# The sub-app
# ---------------------------------------------------------------------------

_SurfaceArg = Annotated[
    str,
    cyclopts.Parameter(
        help="Agent surface (install/update: claude, antigravity; export: any emitter surface)."
    ),
]
_ManifestOpt = Annotated[
    Path | None,
    cyclopts.Parameter(
        name=["--manifest"],
        help="Use this manifest.toml instead of the checkout manifest / packaged snapshot.",
    ),
]
_MarketplaceOpt = Annotated[
    Path | None,
    cyclopts.Parameter(
        name=["--marketplace"],
        help="Shared marketplace root (default: resolved; see `plugin info`).",
    ),
]
_ClaudeBinOpt = Annotated[
    str, cyclopts.Parameter(name=["--claude-bin"], help="claude CLI binary (default: 'claude').")
]
_AgyBinOpt = Annotated[
    str, cyclopts.Parameter(name=["--agy-bin"], help="Antigravity CLI binary (default: 'agy').")
]
_DryRunOpt = Annotated[
    bool, cyclopts.Parameter(name=["--dry-run"], help="Show what would happen; change nothing.")
]
_PluginDirOpt = Annotated[
    str,
    cyclopts.Parameter(name=["--dir"], help="Repo subdirectory holding the bundle (default: plugin)."),
]
_PruneShadowedOpt = Annotated[
    bool,
    cyclopts.Parameter(
        name=["--prune-shadowed"],
        help="Move ~/.claude/skills/<skill>/ and ~/.claude/agents/<plugin>-<agent>.md copies "
        "that shadow this plugin into a timestamped backup. Without it they are only reported.",
    ),
]


def _ships_cisternal_hooks(bundle: AssetBundle) -> bool:
    """True when the bundle installs ``cisternal-hook`` hooks, which need a sessions dir."""
    return any(
        str(getattr(h, "script", "")).split(" ", 1)[0] == "cisternal-hook"
        for h in getattr(bundle, "hook_specs", ()) or ()
    )


def _ensure_sessions_config(bundle: AssetBundle, *, dry_run: bool) -> None:
    """Record ``sessions_dir`` in the user config for a bundle with cisternal hooks.

    The library bakes in no sessions path (derived-data dirs are configuration),
    so installing the hooks is what writes the per-machine entry, visibly. An
    existing entry, including ``"off"``, is left alone.
    """
    if not _ships_cisternal_hooks(bundle):
        return
    import tomllib  # noqa: PLC0415

    from cisternal.usage.paths import (  # noqa: PLC0415
        SESSIONS_CONFIG_KEY,
        default_sessions_value,
        user_config_path,
        write_sessions_config,
    )

    # Only the user config counts: hooks run in other projects and do not see
    # the installing shell's $CISTERNAL_SESSIONS_DIR or its cwd pyproject.toml.
    config = user_config_path()
    if config.is_file():
        try:
            if SESSIONS_CONFIG_KEY in tomllib.loads(config.read_text(encoding="utf-8")):
                return
        except tomllib.TOMLDecodeError as exc:
            raise PluginError(f"{config}: invalid TOML: {exc}") from exc
    value = default_sessions_value()
    if dry_run:
        print(f'would write {SESSIONS_CONFIG_KEY} = "{value}" to {config}')
        return
    config, written = write_sessions_config(value)
    if written:
        print(
            f'cisternal: wrote {SESSIONS_CONFIG_KEY} = "{value}" to {config} '
            "(hook session ledgers; set it to \"off\" to disable)",
            file=sys.stderr,
        )


def _fail(exc: Exception) -> NoReturn:
    # Printed, not logged: a host can hide the cisternal logger. The DEBUG
    # record keeps the same failure in logs without a second copy on screen.
    print(f"error: {exc}", file=sys.stderr)
    _log.debug("cisternal.plugin: %s", exc)
    raise SystemExit(1) from exc


def _require_installable(surface: str) -> None:
    from cisternal.export.registry import list_emitter_surfaces  # noqa: PLC0415

    if surface in INSTALLABLE_SURFACES:
        return
    exportable = ", ".join(sorted(list_emitter_surfaces()))
    raise PluginError(
        f"no installer for surface {surface!r} (installable: {', '.join(INSTALLABLE_SURFACES)}). "
        f"Use `plugin export <surface> --out DIR` for: {exportable}"
    )


def plugin_app(spec: PluginSpec, *, name: str = "plugin") -> cyclopts.App:
    """Build the ``plugin`` sub-app for *spec*; mount it with ``app.command(...)``."""
    app = cyclopts.App(
        name=name,
        help=f"Install, update, or export the {spec.name} agent plugin.",
        version_flags=[],
    )

    def _install_or_update(
        surface: str,
        *,
        manifest: Path | None,
        marketplace: Path | None,
        scope: str,
        claude_bin: str,
        dry_run: bool,
        require_installed: bool,
        prune_shadowed: bool,
        agy_bin: str,
    ) -> None:
        from cisternal.plugin.config import resolve_marketplace_root  # noqa: PLC0415

        try:
            _require_installable(surface)
            if surface == "antigravity":
                claude_only = [
                    flag for flag, given in (
                        ("--marketplace", marketplace is not None),
                        ("--scope", scope != "user"),
                        ("--prune-shadowed", prune_shadowed),
                    ) if given
                ]
                if claude_only:
                    raise PluginError(f"{', '.join(claude_only)}: Claude Code only, not antigravity")
            bundle, source = load_bundle(spec, manifest=manifest)
            if dry_run:
                # Update checks run before anything is printed, so a refusal
                # prints only the error. Install's dry run lists nothing. Hook
                # smoke checks are left out: they would run the bundle's scripts.
                if surface == "antigravity":
                    _antigravity_check(
                        bundle.metadata.name, agy_bin=agy_bin, require_installed=require_installed
                    )
                    _report_antigravity_clashes(bundle, _agy_home())
                    _ensure_sessions_config(bundle, dry_run=True)
                    verb = "update" if require_installed else "install (or update)"
                    print(f"bundle: {source.describe()}")
                    print(f"would {verb} {spec.name} in Antigravity via `{agy_bin} plugin install`")
                    _report_antigravity_skips(bundle)
                else:
                    from cisternal.plugin.config import (  # noqa: PLC0415
                        CONFIG_KEY,
                        GENERATED_DEFAULT,
                        marketplace_root_source,
                        user_config_path,
                    )

                    root, layer = marketplace_root_source(marketplace)
                    if root is None and layer != "unconfigured":
                        raise PluginError(f"plugin marketplace is {layer}")
                    # Unconfigured: dry-run uses the generated root but never writes the config.
                    generated = Path(GENERATED_DEFAULT).expanduser()
                    update_lines: list[str] = []
                    if require_installed:
                        pre = _claude_preflight(
                            bundle,
                            root if root is not None else generated.resolve(),
                            scope=scope,
                            claude_bin=claude_bin,
                            require_installed=True,
                        )
                        update_lines = _claude_update_lines(bundle, pre)
                    _ensure_sessions_config(bundle, dry_run=True)
                    if root is None:
                        root = generated
                        print(f'would write {CONFIG_KEY} = "{GENERATED_DEFAULT}" to {user_config_path()}')
                    print(f"bundle: {source.describe()}")
                    print(f"would publish {bundle.metadata.name} into {root}/plugins/{spec.name}")
                    if require_installed:
                        for line in update_lines:
                            print(line)
                    else:
                        print(f"would install (or update) {spec.name}@<marketplace> in Claude Code (scope={scope})")
            elif surface == "antigravity":
                antigravity_install(bundle, agy_bin=agy_bin, require_installed=require_installed)
                _ensure_sessions_config(bundle, dry_run=False)
            else:
                _smoke_check_claude_bundle(bundle)
                root = resolve_marketplace_root(marketplace)
                # update-all defers to this command rather than rebuilding with
                # a different recipe (it would version from the manifest).
                record = {
                    **source.record,
                    "plugin": spec.name,
                    "update_command": spec.update_command(name),
                }
                claude_install(
                    bundle,
                    record,
                    marketplace=root,
                    scope=scope,
                    claude_bin=claude_bin,
                    require_installed=require_installed,
                    prune_shadowed=prune_shadowed,
                    _smoke_checked=True,
                )
                _ensure_sessions_config(bundle, dry_run=False)

            if spec.post_install is not None:
                spec.post_install(
                    PostInstallContext(
                        surface=surface,
                        scope=scope,
                        dry_run=dry_run,
                        require_installed=require_installed,
                        spec=spec,
                    )
                )
        except (PluginError, ValueError, RuntimeError, OSError) as exc:
            _fail(exc)

    @app.command(name="install")
    def install(
        surface: _SurfaceArg = "claude",
        /,
        *,
        scope: Annotated[
            str,
            cyclopts.Parameter(
                name=["--scope"], help="Claude install scope: user, project, local (default: user)."
            ),
        ] = "user",
        manifest: _ManifestOpt = None,
        marketplace: _MarketplaceOpt = None,
        claude_bin: _ClaudeBinOpt = "claude",
        dry_run: _DryRunOpt = False,
        prune_shadowed: _PruneShadowedOpt = False,
        agy_bin: _AgyBinOpt = "agy",
    ) -> None:
        """Publish this plugin and install it at --scope (updates an install already there)."""
        _install_or_update(
            surface, manifest=manifest, marketplace=marketplace, scope=scope,
            claude_bin=claude_bin, dry_run=dry_run, require_installed=False,
            prune_shadowed=prune_shadowed, agy_bin=agy_bin,
        )

    @app.command(name="update")
    def update(
        surface: _SurfaceArg = "claude",
        /,
        *,
        manifest: _ManifestOpt = None,
        marketplace: _MarketplaceOpt = None,
        claude_bin: _ClaudeBinOpt = "claude",
        dry_run: _DryRunOpt = False,
        prune_shadowed: _PruneShadowedOpt = False,
        agy_bin: _AgyBinOpt = "agy",
    ) -> None:
        """Republish this plugin and update every installed copy (fails if not installed)."""
        _install_or_update(
            surface, manifest=manifest, marketplace=marketplace, scope="user",
            claude_bin=claude_bin, dry_run=dry_run, require_installed=True,
            prune_shadowed=prune_shadowed, agy_bin=agy_bin,
        )

    @app.command(name="export")
    def export(
        surface: _SurfaceArg,
        /,
        *,
        out: Annotated[
            Path, cyclopts.Parameter(name=["--out"], help="Directory to write the bundle into.")
        ],
        manifest: _ManifestOpt = None,
        emit_command_bodies: Annotated[
            bool,
            cyclopts.Parameter(
                name=["--emit-command-bodies"], help="Emit commands/<name>.md (claude only)."
            ),
        ] = False,
        dry_run: _DryRunOpt = False,
    ) -> None:
        """Write this plugin's bundle for one surface into --out (files only; no install)."""
        from cisternal.export.registry import get_emitter, list_emitter_surfaces  # noqa: PLC0415
        from cisternal.export.write import write_bundle  # noqa: PLC0415

        try:
            if surface not in list_emitter_surfaces():
                raise PluginError(
                    f"unknown surface {surface!r}; choose from: "
                    f"{', '.join(sorted(list_emitter_surfaces()))}"
                )
            bundle, source = load_bundle(spec, manifest=manifest)
            emitter = get_emitter(
                surface, emit_command_bodies=emit_command_bodies and surface == "claude"
            )
            if emitter is None:
                raise PluginError(f"could not load emitter for surface {surface!r}")
            result = write_bundle(emitter.emit(bundle), out, dry_run=dry_run)
        except (PluginError, ValueError, OSError) as exc:
            _fail(exc)
        if surface == "antigravity":
            _report_antigravity_skips(bundle)
        if surface == "jcode":
            from cisternal.export.jcode import jcode_skips  # noqa: PLC0415

            for line in jcode_skips(bundle):
                print(line)
        if surface == "pi":
            from cisternal.export.pi import pi_mcp_note  # noqa: PLC0415

            note = pi_mcp_note(bundle)
            if note:
                print(note)
        for path, sha256 in result.files:
            print(f"{path}  {sha256}" if dry_run else path)
        if not dry_run:
            print(f"exported {spec.name} ({surface}) from {source.describe()} -> {out}")

    @app.command(name="info")
    def info() -> None:
        """Show where the bundle and the marketplace resolve from (read-only)."""
        from cisternal.plugin.config import marketplace_root_source  # noqa: PLC0415

        try:
            source = locate_bundle(spec).describe()
        except PluginError as exc:
            source = f"none ({exc})"
        try:
            root, layer = marketplace_root_source()
        except ValueError as exc:
            root, layer = None, f"error: {exc}"
        print(f"plugin:      {spec.name} (package {spec.package})")
        print(f"bundle:      {source}")
        if root is None and layer == "unconfigured":
            from cisternal.plugin.config import (  # noqa: PLC0415
                CONFIG_KEY,
                GENERATED_DEFAULT,
                user_config_path,
            )

            layer = (
                f"unconfigured; the first install writes {CONFIG_KEY} = "
                f'"{GENERATED_DEFAULT}" to {user_config_path()}'
            )
        print(f"marketplace: {root if root else '-'} [{layer}]")
        print(f"installable: {', '.join(INSTALLABLE_SURFACES)}")

    @app.command(name="repo-bundle")
    def repo_bundle(
        *,
        root: Annotated[
            Path | None,
            cyclopts.Parameter(
                name=["--root"],
                help="Repo root to write into (default: the checkout the manifest lives in).",
            ),
        ] = None,
        plugin_dir: _PluginDirOpt = "plugin",
        check: Annotated[
            bool,
            cyclopts.Parameter(
                name=["--check"],
                help="Write nothing; exit 1 if the committed bundle is missing or stale (CI).",
            ),
        ] = False,
        manifest: _ManifestOpt = None,
    ) -> None:
        """Make this repo installable from GitHub (`/plugin marketplace add <owner>/<repo>`).

        Writes the Claude bundle to <root>/<dir>/ and a one-entry
        <root>/.claude-plugin/marketplace.json pointing at it. Commit both, and
        run with --check in CI so they never drift from the manifest.
        """
        from cisternal.plugin.repo import (  # noqa: PLC0415
            ROOT_MARKETPLACE,
            check_repo_bundle,
            repo_bundle_files,
            write_repo_bundle,
        )

        try:
            bundle, source = load_bundle(spec, manifest=manifest)
            if root is None:
                if source.kind == "snapshot":
                    raise PluginError(
                        "repo-bundle needs a source checkout; pass --root or --manifest"
                    )
                root = source.path.parent.parent  # <root>/.praxia/manifest.toml
            version, files = repo_bundle_files(bundle, plugin_dir=plugin_dir)
            if check:
                problems = check_repo_bundle(root, files, plugin_dir=plugin_dir)
                if problems:
                    raise PluginError(
                        "committed plugin bundle is out of date ("
                        + "; ".join(problems[:10])
                        + (f"; +{len(problems) - 10} more" if len(problems) > 10 else "")
                        + f"); rerun `{spec.cli or 'plugin'} plugin repo-bundle`"
                    )
                print(f"repo bundle up to date: {root / plugin_dir} ({version})")
                return
            write_repo_bundle(root, files, plugin_dir=plugin_dir)
        except (PluginError, ValueError, RuntimeError, OSError) as exc:
            _fail(exc)
        print(f"wrote {root / plugin_dir} and {root / ROOT_MARKETPLACE} ({version})")
        print(f"install: /plugin marketplace add <owner>/<repo>  then  /plugin install {spec.name}@{spec.name}")

    @app.command(name="index-entry")
    def index_entry_cmd(
        *,
        repo: Annotated[
            str, cyclopts.Parameter(name=["--repo"], help="GitHub owner/repo holding the bundle.")
        ],
        plugin_dir: _PluginDirOpt = "plugin",
        ref: Annotated[
            str | None,
            cyclopts.Parameter(name=["--ref"], help="Tag/branch to pin (default: v<version>)."),
        ] = None,
        manifest: _ManifestOpt = None,
    ) -> None:
        """Print this plugin's entry for a family index marketplace (git-subdir, pinned)."""
        from cisternal.plugin.repo import index_entry  # noqa: PLC0415

        try:
            bundle, _ = load_bundle(spec, manifest=manifest)
            entry = index_entry(bundle, repo=repo, plugin_dir=plugin_dir, ref=ref)
        except (PluginError, ValueError) as exc:
            _fail(exc)
        print(json.dumps(entry, indent=2))

    return app
