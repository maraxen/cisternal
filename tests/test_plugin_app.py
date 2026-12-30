"""Tests for the mountable `<tool> plugin` sub-app (cisternal.plugin).

Fake packages are built under tmp_path to exercise both bundle sources a
real tool hits: a source checkout (editable install) and a packaged
snapshot (wheel install). A fake `claude` script records every invocation,
so no real Claude Code state is touched.
"""

from __future__ import annotations

import importlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "manifest_minimal"
FIXTURE_MANIFEST = FIXTURE_ROOT / ".praxia" / "manifest.toml"
PLUGIN = "fixture-plugin"  # [plugin].name in the fixture manifest
REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No real marketplace config, no legacy dir, a clean registry."""
    from cisternal.registration.registry import clear_registry

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("CISTERNAL_PLUGIN_MARKETPLACE", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    monkeypatch.chdir(tmp_path)
    clear_registry()


def _make_checkout(tmp_path: Path, pkg: str) -> Path:
    """repo/.praxia/manifest.toml + repo/src/<pkg>/ -- an editable-install layout."""
    repo = tmp_path / f"repo_{pkg}"
    shutil.copytree(FIXTURE_ROOT, repo)
    (repo / "src" / pkg).mkdir(parents=True)
    (repo / "src" / pkg / "__init__.py").write_text("", encoding="utf-8")
    return repo / "src"


def _make_wheel(tmp_path: Path, pkg: str) -> Path:
    """site-packages/<pkg>/agent_plugin.json -- a wheel-install layout."""
    from cisternal.assets.manifest import ManifestAssetSource
    from cisternal.assets.snapshot import dumps_snapshot

    site = tmp_path / "venv" / "lib" / "site-packages"
    (site / pkg).mkdir(parents=True)
    (site / pkg / "__init__.py").write_text("", encoding="utf-8")
    bundle = ManifestAssetSource(FIXTURE_MANIFEST).load().bundle
    (site / pkg / "agent_plugin.json").write_text(dumps_snapshot(bundle), encoding="utf-8")
    return site


def _import_from(path: Path, pkg: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(path))
    monkeypatch.delitem(sys.modules, pkg, raising=False)
    importlib.invalidate_caches()


def _spec(pkg: str):
    from cisternal.plugin import PluginSpec

    return PluginSpec(name=PLUGIN, package=pkg, version="1.0.0", cli="fx")


def _run(app, args: list[str], *, exit_code: int = 0) -> None:
    try:
        app(args)
    except SystemExit as exc:
        assert (exc.code or 0) == exit_code, f"exit {exc.code}, expected {exit_code}"
    else:
        assert exit_code == 0


def _fake_claude(
    tmp_path: Path,
    *,
    installed: dict[str, tuple[str, str]] | list[tuple[str, str, str]] | None = None,
    marketplaces: dict[str, str] | None = None,
    remote_marketplaces: dict[str, str] | None = None,
    fail_update_scopes: tuple[str, ...] = (),
) -> tuple[Path, Path]:
    """installed: {id: (version, scope)} or [(id, version, scope)];
    marketplaces: {name: directory path}; remote_marketplaces: {name: repo}."""
    if isinstance(installed, dict):
        installed = [(i, v, sc) for i, (v, sc) in installed.items()]
    plugins = [{"id": i, "version": v, "scope": sc} for i, v, sc in (installed or [])]
    mkts = [{"name": n, "source": "directory", "path": p} for n, p in (marketplaces or {}).items()]
    mkts += [{"name": n, "source": "github", "repo": r} for n, r in (remote_marketplaces or {}).items()]
    log = tmp_path / "claude_calls.jsonl"
    script = tmp_path / "fake_claude"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1:4] == ['plugin', 'marketplace', 'list']:\n"
        f"    print(json.dumps({mkts!r}))\n"
        "elif sys.argv[1:3] == ['plugin', 'list']:\n"
        f"    print(json.dumps({plugins!r}))\n"
        "elif sys.argv[1:3] == ['plugin', 'update'] and '--scope' in sys.argv:\n"
        f"    if sys.argv[sys.argv.index('--scope') + 1] in {list(fail_update_scopes)!r}:\n"
        "        sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, log


def _calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _mutating(log: Path) -> list[list[str]]:
    return [c for c in _calls(log) if "list" not in c]


# ---------------------------------------------------------------------------
# snapshot round trip
# ---------------------------------------------------------------------------


def test_snapshot_round_trips_and_rejects_unknown_schema() -> None:
    from cisternal.assets.manifest import ManifestAssetSource
    from cisternal.assets.snapshot import dumps_snapshot, loads_snapshot

    bundle = ManifestAssetSource(FIXTURE_MANIFEST).load().bundle
    assert bundle.skills and bundle.agents  # the fixture is not vacuous
    text = dumps_snapshot(bundle)
    assert loads_snapshot(text) == bundle
    assert dumps_snapshot(loads_snapshot(text)) == text

    doc = json.loads(text)
    doc["schema"] = 999
    with pytest.raises(ValueError, match="schema"):
        loads_snapshot(json.dumps(doc))
    for broken in ({"schema": 1}, {"schema": 1, "bundle": []}, {"schema": 1, "bundle": {"skills": [1]}}):
        with pytest.raises(ValueError, match="malformed"):
            loads_snapshot(json.dumps(broken))


def test_snapshot_check_detects_drift(tmp_path: Path) -> None:
    from cisternal.cli import app

    out = tmp_path / "pkg" / "agent_plugin.json"
    base = ["assets", "snapshot", "--manifest", str(FIXTURE_MANIFEST), "--out", str(out)]
    _run(app, [*base, "--check"], exit_code=1)  # missing
    _run(app, base)
    _run(app, [*base, "--check"])
    out.write_text(out.read_text(encoding="utf-8").replace("demo-skill", "renamed"), encoding="utf-8")
    _run(app, [*base, "--check"], exit_code=1)  # stale


def test_cisternal_packaged_snapshot_matches_its_manifest() -> None:
    """The shipped src/cisternal/agent_plugin.json must track .praxia/manifest.toml."""
    from cisternal.cli import app

    _run(
        app,
        [
            "assets", "snapshot", "--check",
            "--manifest", str(REPO_ROOT / ".praxia" / "manifest.toml"),
            "--out", str(REPO_ROOT / "src" / "cisternal" / "agent_plugin.json"),
        ],
    )


# ---------------------------------------------------------------------------
# locating the bundle
# ---------------------------------------------------------------------------


def test_checkout_manifest_wins_in_a_source_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cisternal.plugin import locate_bundle

    _import_from(_make_checkout(tmp_path, "fx_checkout"), "fx_checkout", monkeypatch)
    source = locate_bundle(_spec("fx_checkout"))
    assert source.kind == "checkout"
    assert source.path == tmp_path / "repo_fx_checkout" / ".praxia" / "manifest.toml"


def test_wheel_install_uses_packaged_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cisternal.plugin import locate_bundle

    site = _make_wheel(tmp_path, "fx_wheel")
    # A manifest above site-packages (e.g. the project owning the venv) must be ignored.
    shutil.copytree(FIXTURE_ROOT / ".praxia", tmp_path / "venv" / ".praxia")
    _import_from(site, "fx_wheel", monkeypatch)
    source = locate_bundle(_spec("fx_wheel"))
    assert source.kind == "snapshot"
    assert source.record == {"package": "fx_wheel", "snapshot": "agent_plugin.json", "registry": "default"}


def test_manifest_for_another_plugin_is_not_picked_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cisternal.plugin import PluginError, PluginSpec, locate_bundle

    _import_from(_make_checkout(tmp_path, "fx_other"), "fx_other", monkeypatch)
    with pytest.raises(PluginError, match="no plugin bundle"):
        locate_bundle(PluginSpec(name="some-other-plugin", package="fx_other"))


def test_checkout_and_snapshot_emit_identical_bundles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wheel path must install exactly what the source checkout would."""
    from cisternal.export.claude import ClaudeEmitter
    from cisternal.plugin import load_bundle

    _import_from(_make_checkout(tmp_path, "fx_a"), "fx_a", monkeypatch)
    _import_from(_make_wheel(tmp_path, "fx_b"), "fx_b", monkeypatch)
    from_checkout, s1 = load_bundle(_spec("fx_a"))
    from_wheel, s2 = load_bundle(_spec("fx_b"))
    assert (s1.kind, s2.kind) == ("checkout", "snapshot")
    assert ClaudeEmitter().emit(from_checkout) == ClaudeEmitter().emit(from_wheel)


# ---------------------------------------------------------------------------
# marketplace location
# ---------------------------------------------------------------------------


def test_marketplace_resolution_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cisternal.plugin import marketplace_root_source, resolve_marketplace_root

    assert marketplace_root_source() == (None, "unconfigured")
    # An existing directory at the generated default is not used implicitly:
    # only the config file decides.
    (tmp_path / "home" / ".cisternal" / "claude-plugin-marketplace").mkdir(parents=True)
    assert marketplace_root_source() == (None, "unconfigured")

    config = tmp_path / "xdg" / "cisternal" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('plugin_marketplace = "mkt-user"\n', encoding="utf-8")
    assert marketplace_root_source()[0] == (config.parent / "mkt-user").resolve()

    (tmp_path / "pyproject.toml").write_text(
        '[tool.cisternal]\nplugin_marketplace = "mkt-proj"\n', encoding="utf-8"
    )
    nested = tmp_path / "sub" / "dir"
    nested.mkdir(parents=True)
    root, layer = marketplace_root_source(start=nested)
    assert root == (tmp_path / "mkt-proj").resolve() and "pyproject.toml" in layer

    monkeypatch.setenv("CISTERNAL_PLUGIN_MARKETPLACE", str(tmp_path / "mkt-env"))
    assert marketplace_root_source() == ((tmp_path / "mkt-env").resolve(), "$CISTERNAL_PLUGIN_MARKETPLACE")
    assert marketplace_root_source(tmp_path / "x")[1] == "argument"

    monkeypatch.setenv("CISTERNAL_PLUGIN_MARKETPLACE", "none")
    assert marketplace_root_source()[0] is None
    with pytest.raises(ValueError, match="disabled"):
        resolve_marketplace_root()  # opted out: never generated


def test_malformed_marketplace_config_fails_loudly(tmp_path: Path) -> None:
    from cisternal.plugin import marketplace_root_source

    config = tmp_path / "xdg" / "cisternal" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("plugin_marketplace = [", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid TOML"):
        marketplace_root_source()
    config.write_text("plugin_marketplace = 3\n", encoding="utf-8")
    with pytest.raises(ValueError, match="non-empty string"):
        marketplace_root_source()


@pytest.mark.parametrize(
    "body", ['[tool]\ncisternal = "~/mkt"\n', "[tool]\ncisternal = 3\n", "tool = 1\n"]
)
def test_non_table_tool_cisternal_is_an_error_not_a_skip(tmp_path: Path, body: str) -> None:
    from cisternal.plugin import marketplace_root_source

    (tmp_path / "pyproject.toml").write_text(body, encoding="utf-8")
    with pytest.raises(ValueError, match="must be a table"):
        marketplace_root_source()


def test_info_reports_a_malformed_config_instead_of_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from cisternal.plugin import plugin_app

    _import_from(_make_wheel(tmp_path, "fx_info"), "fx_info", monkeypatch)
    (tmp_path / "pyproject.toml").write_text("[tool\n", encoding="utf-8")
    _run(plugin_app(_spec("fx_info")), ["info"])
    assert "invalid TOML" in capsys.readouterr().out


def test_unconfigured_resolve_generates_the_user_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import tomllib

    from cisternal.plugin import marketplace_root_source, resolve_marketplace_root

    config = tmp_path / "xdg" / "cisternal" / "config.toml"
    root = resolve_marketplace_root()
    assert root == tmp_path / "home" / ".cisternal" / "claude-plugin-marketplace"
    doc = tomllib.loads(config.read_text(encoding="utf-8"))
    assert doc == {"plugin_marketplace": "~/.cisternal/claude-plugin-marketplace"}
    assert str(config) in capsys.readouterr().err
    # From now on the config file is the layer that decides; nothing is rewritten.
    before = config.read_text(encoding="utf-8")
    assert marketplace_root_source() == (root, str(config))
    resolve_marketplace_root()
    assert config.read_text(encoding="utf-8") == before


def test_generation_keeps_an_existing_config_file(tmp_path: Path) -> None:
    import tomllib

    from cisternal.plugin import resolve_marketplace_root

    config = tmp_path / "xdg" / "cisternal" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('# mine\n[other]\nkey = 1\n', encoding="utf-8")
    resolve_marketplace_root()
    doc = tomllib.loads(config.read_text(encoding="utf-8"))
    assert doc["plugin_marketplace"] == "~/.cisternal/claude-plugin-marketplace"
    assert doc["other"] == {"key": 1}  # key landed top-level, table untouched
    assert "# mine" in config.read_text(encoding="utf-8")


def test_malformed_config_is_not_overwritten(tmp_path: Path) -> None:
    from cisternal.plugin import resolve_marketplace_root

    config = tmp_path / "xdg" / "cisternal" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[broken\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid TOML"):
        resolve_marketplace_root()
    assert config.read_text(encoding="utf-8") == "[broken\n"


def test_install_with_nothing_configured_generates_config_and_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cisternal.plugin import plugin_app

    _import_from(_make_wheel(tmp_path, "fx_nomkt"), "fx_nomkt", monkeypatch)
    claude, log = _fake_claude(tmp_path)
    _run(plugin_app(_spec("fx_nomkt")), ["install", "claude", "--claude-bin", str(claude)])
    mkt = tmp_path / "home" / ".cisternal" / "claude-plugin-marketplace"
    assert (tmp_path / "xdg" / "cisternal" / "config.toml").is_file()
    assert (mkt / "plugins" / PLUGIN / ".claude-plugin" / "plugin.json").is_file()
    assert ["plugin", "marketplace", "add", str(mkt)] in _calls(log)


def test_dry_run_never_generates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                 capsys: pytest.CaptureFixture[str]) -> None:
    from cisternal.plugin import plugin_app

    _import_from(_make_wheel(tmp_path, "fx_dry"), "fx_dry", monkeypatch)
    claude, log = _fake_claude(tmp_path)
    _run(plugin_app(_spec("fx_dry")), ["install", "--dry-run", "--claude-bin", str(claude)])
    assert "would write plugin_marketplace" in capsys.readouterr().out
    assert not (tmp_path / "xdg" / "cisternal" / "config.toml").exists()
    assert _calls(log) == []


def test_info_never_generates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                              capsys: pytest.CaptureFixture[str]) -> None:
    from cisternal.plugin import plugin_app

    _import_from(_make_wheel(tmp_path, "fx_ro"), "fx_ro", monkeypatch)
    _run(plugin_app(_spec("fx_ro")), ["info"])
    assert "the first install writes plugin_marketplace" in capsys.readouterr().out
    assert not (tmp_path / "xdg" / "cisternal" / "config.toml").exists()


def test_disabled_marketplace_install_fails_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from cisternal.plugin import plugin_app

    monkeypatch.setenv("CISTERNAL_PLUGIN_MARKETPLACE", "none")
    _import_from(_make_wheel(tmp_path, "fx_off"), "fx_off", monkeypatch)
    claude, log = _fake_claude(tmp_path)
    _run(plugin_app(_spec("fx_off")), ["install", "--claude-bin", str(claude)], exit_code=1)
    assert "disabled" in capsys.readouterr().err
    assert not (tmp_path / "xdg" / "cisternal" / "config.toml").exists()
    assert _calls(log) == []


# ---------------------------------------------------------------------------
# install / update against a fake claude
# ---------------------------------------------------------------------------


@pytest.fixture
def wheel_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from cisternal.plugin import plugin_app

    _import_from(_make_wheel(tmp_path, "fx_tool"), "fx_tool", monkeypatch)
    return plugin_app(_spec("fx_tool"))


def _published_version(marketplace: Path) -> str:
    plugin_json = marketplace / "plugins" / PLUGIN / ".claude-plugin" / "plugin.json"
    return json.loads(plugin_json.read_text(encoding="utf-8"))["version"]


def test_install_from_wheel_registers_marketplace_and_installs(tmp_path: Path, wheel_app) -> None:
    mkt = tmp_path / "mkt"
    claude, log = _fake_claude(tmp_path)
    _run(wheel_app, ["install", "claude", "--marketplace", str(mkt), "--claude-bin", str(claude)])

    assert (mkt / "plugins" / PLUGIN / "skills" / "demo-skill" / "SKILL.md").is_file()
    assert _published_version(mkt).startswith("1.0.0+")  # spec version, not the manifest's
    assert _mutating(log) == [
        ["plugin", "marketplace", "add", str(mkt.resolve())],
        ["plugin", "install", f"{PLUGIN}@cisternal-local", "--scope", "user"],
    ]
    sidecar = json.loads(
        (mkt / "plugins" / PLUGIN / ".claude-plugin" / "cisternal-source.json").read_text("utf-8")
    )
    assert sidecar["update_command"] == "fx plugin update claude"
    assert sidecar["package"] == "fx_tool"


def test_install_when_current_is_a_no_op(tmp_path: Path, wheel_app) -> None:
    mkt = tmp_path / "mkt"
    first, _ = _fake_claude(tmp_path)
    _run(wheel_app, ["install", "--marketplace", str(mkt), "--claude-bin", str(first)])
    version = _published_version(mkt)

    (tmp_path / "claude_calls.jsonl").unlink()
    claude, log = _fake_claude(
        tmp_path,
        installed={f"{PLUGIN}@cisternal-local": (version, "user")},
        marketplaces={"cisternal-local": str(mkt)},
    )
    _run(wheel_app, ["install", "--marketplace", str(mkt), "--claude-bin", str(claude)])
    assert _mutating(log) == []


def test_update_targets_the_installed_scope(tmp_path: Path, wheel_app) -> None:
    mkt = tmp_path / "mkt"
    claude, log = _fake_claude(
        tmp_path,
        installed={f"{PLUGIN}@cisternal-local": ("0.9.0+old", "project")},
        marketplaces={"cisternal-local": str(mkt)},
    )
    _run(wheel_app, ["update", "claude", "--marketplace", str(mkt), "--claude-bin", str(claude)])
    assert _mutating(log) == [
        ["plugin", "marketplace", "update", "cisternal-local"],
        ["plugin", "update", f"{PLUGIN}@cisternal-local", "--scope", "project"],
    ]


def test_update_when_not_installed_fails(tmp_path: Path, wheel_app) -> None:
    claude, log = _fake_claude(tmp_path)
    _run(
        wheel_app,
        ["update", "--marketplace", str(tmp_path / "mkt"), "--claude-bin", str(claude)],
        exit_code=1,
    )
    assert not any(c[:2] == ["plugin", "install"] for c in _calls(log))


def test_same_named_marketplace_elsewhere_is_refused(tmp_path: Path, wheel_app) -> None:
    claude, log = _fake_claude(tmp_path, marketplaces={"cisternal-local": str(tmp_path / "other")})
    _run(
        wheel_app,
        ["install", "--marketplace", str(tmp_path / "mkt"), "--claude-bin", str(claude)],
        exit_code=1,
    )
    assert _mutating(log) == []


def test_dry_run_changes_nothing(tmp_path: Path, wheel_app) -> None:
    mkt = tmp_path / "mkt"
    claude, log = _fake_claude(tmp_path)
    _run(wheel_app, ["install", "--dry-run", "--marketplace", str(mkt), "--claude-bin", str(claude)])
    assert not mkt.exists()
    assert _calls(log) == []


def test_surface_without_installer_points_at_export(
    tmp_path: Path, wheel_app, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(wheel_app, ["install", "cursor", "--marketplace", str(tmp_path / "mkt")], exit_code=1)
    assert "plugin export" in capsys.readouterr().err


def test_export_writes_any_surface(tmp_path: Path, wheel_app) -> None:
    out = tmp_path / "cursor-out"
    _run(wheel_app, ["export", "cursor", "--out", str(out)])
    assert (out / ".cursor-plugin" / "plugin.json").is_file()
    _run(wheel_app, ["export", "nope", "--out", str(out)], exit_code=1)


def test_update_refusal_writes_nothing(tmp_path: Path, wheel_app) -> None:
    mkt = tmp_path / "mkt"
    claude, log = _fake_claude(tmp_path)
    _run(wheel_app, ["update", "--marketplace", str(mkt), "--claude-bin", str(claude)], exit_code=1)
    assert not mkt.exists()
    assert _mutating(log) == []


def test_same_named_remote_marketplace_is_refused(tmp_path: Path, wheel_app) -> None:
    mkt = tmp_path / "mkt"
    claude, log = _fake_claude(tmp_path, remote_marketplaces={"cisternal-local": "someone/plugins"})
    _run(wheel_app, ["install", "--marketplace", str(mkt), "--claude-bin", str(claude)], exit_code=1)
    assert not mkt.exists()  # refused before publishing
    assert _mutating(log) == []


def test_every_stale_scope_is_updated(tmp_path: Path, wheel_app) -> None:
    mkt = tmp_path / "mkt"
    first, _ = _fake_claude(tmp_path)
    _run(wheel_app, ["install", "--marketplace", str(mkt), "--claude-bin", str(first)])
    current = _published_version(mkt)
    (tmp_path / "claude_calls.jsonl").unlink()

    pid = f"{PLUGIN}@cisternal-local"
    claude, log = _fake_claude(
        tmp_path,
        installed=[(pid, current, "project"), (pid, "0.1+old", "user"), (pid, "0.2+old", "local")],
        marketplaces={"cisternal-local": str(mkt)},
    )
    _run(wheel_app, ["update", "--marketplace", str(mkt), "--claude-bin", str(claude)])
    assert _mutating(log) == [
        ["plugin", "marketplace", "update", "cisternal-local"],
        ["plugin", "update", pid, "--scope", "user"],
        ["plugin", "update", pid, "--scope", "local"],
    ]


def test_a_failing_scope_is_reported_without_skipping_the_rest(tmp_path: Path, wheel_app) -> None:
    mkt = tmp_path / "mkt"
    pid = f"{PLUGIN}@cisternal-local"
    claude, log = _fake_claude(
        tmp_path,
        installed=[(pid, "0.1+old", "project"), (pid, "0.1+old", "user")],
        marketplaces={"cisternal-local": str(mkt)},
        fail_update_scopes=("project",),
    )
    _run(wheel_app, ["update", "--marketplace", str(mkt), "--claude-bin", str(claude)], exit_code=1)
    assert ["plugin", "update", pid, "--scope", "user"] in _calls(log)


def test_install_at_a_new_scope_ignores_installs_elsewhere(tmp_path: Path, wheel_app) -> None:
    """`install --scope project` with only a user install must install at project."""
    mkt = tmp_path / "mkt"
    pid = f"{PLUGIN}@cisternal-local"
    claude, log = _fake_claude(
        tmp_path,
        installed=[(pid, "0.1+old", "user")],
        marketplaces={"cisternal-local": str(mkt)},
    )
    _run(wheel_app, ["install", "--scope", "project", "--marketplace", str(mkt), "--claude-bin", str(claude)])
    assert _mutating(log) == [["plugin", "install", pid, "--scope", "project"]]


def test_install_only_updates_its_own_scope(tmp_path: Path, wheel_app) -> None:
    mkt = tmp_path / "mkt"
    pid = f"{PLUGIN}@cisternal-local"
    claude, log = _fake_claude(
        tmp_path,
        installed=[(pid, "0.1+old", "user"), (pid, "0.1+old", "project")],
        marketplaces={"cisternal-local": str(mkt)},
    )
    _run(wheel_app, ["install", "--marketplace", str(mkt), "--claude-bin", str(claude)])
    assert _mutating(log) == [
        ["plugin", "marketplace", "update", "cisternal-local"],
        ["plugin", "update", pid, "--scope", "user"],
    ]


def test_prune_shadowed_is_accepted_and_prunes(
    tmp_path: Path, wheel_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    shadow = tmp_path / "claude-home" / "skills" / "demo-skill"
    shadow.mkdir(parents=True)
    monkeypatch.setenv("CISTERNAL_SHADOW_BACKUP_DIR", str(tmp_path / "backup"))
    claude, _ = _fake_claude(tmp_path)
    _run(wheel_app, ["install", "--prune-shadowed", "--marketplace", str(tmp_path / "mkt"),
                     "--claude-bin", str(claude)])
    assert not shadow.exists()
    assert list((tmp_path / "backup").rglob("demo-skill"))


def test_generation_writes_through_a_symlinked_config(tmp_path: Path) -> None:
    import tomllib

    from cisternal.plugin import resolve_marketplace_root

    target = tmp_path / "dotfiles" / "cisternal.toml"
    target.parent.mkdir()
    target.write_text("[other]\nkey = 1\n", encoding="utf-8")
    target.chmod(0o640)
    link = tmp_path / "xdg" / "cisternal" / "config.toml"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)

    resolve_marketplace_root()
    assert link.is_symlink() and link.resolve() == target
    assert "plugin_marketplace" in tomllib.loads(target.read_text(encoding="utf-8"))
    assert target.stat().st_mode & 0o777 == 0o640


def test_update_command_without_cli_name(monkeypatch: pytest.MonkeyPatch) -> None:
    from cisternal.plugin import PluginSpec

    spec = PluginSpec(name="x", package="xpkg")
    monkeypatch.setattr(sys, "argv", ["/venv/lib/xpkg/__main__.py", "plugin"])
    assert spec.update_command() == "python -m xpkg plugin update claude"
    monkeypatch.setattr(sys, "argv", ["/venv/bin/xp", "plugin"])
    assert spec.update_command() == "xp plugin update claude"


def test_update_all_defers_to_the_owning_tool(
    tmp_path: Path, wheel_app, capsys: pytest.CaptureFixture[str]
) -> None:
    from cisternal.cli import app

    mkt = tmp_path / "mkt"
    claude, _ = _fake_claude(tmp_path)
    _run(wheel_app, ["install", "--marketplace", str(mkt), "--claude-bin", str(claude)])
    version = _published_version(mkt)
    capsys.readouterr()

    _run(app, ["assets", "update-all", "--marketplace", str(mkt), "--no-refresh"])
    assert "run `fx plugin update claude`" in capsys.readouterr().out
    assert _published_version(mkt) == version  # not rebuilt with the manifest's version


def test_cisternal_mounts_its_own_plugin_app(capsys: pytest.CaptureFixture[str]) -> None:
    from cisternal.cli import app

    _run(app, ["plugin", "info"])
    out = capsys.readouterr().out
    assert "plugin:      cisternal" in out
    assert "bundle:      checkout:" in out


# ---------------------------------------------------------------------------
# install / update against a fake agy (Antigravity)
# ---------------------------------------------------------------------------


def _fake_agy(tmp_path: Path, *, installed: tuple[str, ...] = ()) -> tuple[Path, Path, Path]:
    """Records calls; `plugin install <dir>` snapshots the staged dir's files."""
    log = tmp_path / "agy_calls.jsonl"
    staged = tmp_path / "agy_staged.json"
    listing = [{"name": n, "enabled": True} for n in installed]
    script = tmp_path / "fake_agy"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1:3] == ['plugin', 'list']:\n"
        f"    print(json.dumps({listing!r}))\n"
        "elif sys.argv[1:3] == ['plugin', 'install']:\n"
        "    root = sys.argv[3]\n"
        "    files = sorted(os.path.relpath(os.path.join(d, f), root)\n"
        "                   for d, _, fs in os.walk(root) for f in fs)\n"
        f"    open({str(staged)!r}, 'w').write(json.dumps({{'dir': root, 'files': files}}))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, log, staged


def test_antigravity_install_stages_the_emitted_bundle(tmp_path: Path, wheel_app) -> None:
    agy, log, staged = _fake_agy(tmp_path)
    _run(wheel_app, ["install", "antigravity", "--agy-bin", str(agy)])

    calls = _calls(log)
    assert len(calls) == 1 and calls[0][:2] == ["plugin", "install"]
    snap = json.loads(staged.read_text(encoding="utf-8"))
    assert Path(snap["dir"]).name == PLUGIN  # agy names the install after the dir
    assert "plugin.json" in snap["files"]
    assert "skills/demo-skill/SKILL.md" in snap["files"]
    assert not Path(snap["dir"]).exists()  # staging is cleaned up after agy copies it


def test_antigravity_update_requires_an_install(tmp_path: Path, wheel_app) -> None:
    agy, log, _ = _fake_agy(tmp_path)
    _run(wheel_app, ["update", "antigravity", "--agy-bin", str(agy)], exit_code=1)
    assert _mutating(log) == []

    (tmp_path / "agy_calls.jsonl").unlink()
    agy, log, _ = _fake_agy(tmp_path, installed=(PLUGIN,))
    _run(wheel_app, ["update", "antigravity", "--agy-bin", str(agy)])
    assert [c[:2] for c in _mutating(log)] == [["plugin", "install"]]


def test_antigravity_dry_run_changes_nothing(tmp_path: Path, wheel_app) -> None:
    agy, log, _ = _fake_agy(tmp_path)
    _run(wheel_app, ["install", "antigravity", "--dry-run", "--agy-bin", str(agy)])
    assert _calls(log) == []


@pytest.mark.parametrize(
    "flags", [["--scope", "project"], ["--marketplace", "mkt"], ["--prune-shadowed"]]
)
def test_antigravity_refuses_claude_only_flags(tmp_path: Path, wheel_app, flags: list[str]) -> None:
    agy, log, _ = _fake_agy(tmp_path)
    _run(wheel_app, ["install", "antigravity", "--agy-bin", str(agy), *flags], exit_code=1)
    assert _calls(log) == []


def test_antigravity_install_failure_exits_nonzero(tmp_path: Path, wheel_app) -> None:
    missing = str(tmp_path / "no-such-agy")
    _run(wheel_app, ["install", "antigravity", "--agy-bin", missing], exit_code=1)


# ---------------------------------------------------------------------------
# failures reach stderr, even when the host hides the cisternal logger
# ---------------------------------------------------------------------------


@pytest.fixture
def hidden_cisternal_logger():
    """A host that does not surface the `cisternal` logger: no propagation, no output."""
    import logging

    logger = logging.getLogger("cisternal")
    saved_propagate, saved_handlers = logger.propagate, list(logger.handlers)
    logger.propagate = False
    logger.addHandler(logging.NullHandler())
    yield
    logger.propagate = saved_propagate
    logger.handlers = saved_handlers


@pytest.mark.parametrize(
    "argv", [["update", "cursor"], ["update", "cursor", "--dry-run"], ["install", "cursor", "--dry-run"]]
)
def test_failure_reaches_stderr_when_the_logger_is_hidden(
    tmp_path: Path,
    wheel_app,
    capsys: pytest.CaptureFixture[str],
    hidden_cisternal_logger: None,
    argv: list[str],
) -> None:
    _run(wheel_app, argv, exit_code=1)
    err_lines = capsys.readouterr().err.splitlines()
    errors = [line for line in err_lines if line.startswith("error:")]
    assert len(errors) == 1
    assert "no installer for surface 'cursor'" in errors[0]


def test_failure_is_printed_once_under_default_logging() -> None:
    # A new process: pytest's own log handlers would hide a second copy.
    code = "from cisternal.plugin.app import _fail; _fail(ValueError('boom'))"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert (result.returncode, result.stdout, result.stderr) == (1, "", "error: boom\n")


# ---------------------------------------------------------------------------
# update --dry-run checks what the real update would do (debt 4661)
# ---------------------------------------------------------------------------


def _error_line(err: str) -> str:
    lines = [line for line in err.splitlines() if line.startswith("error:")]
    assert len(lines) == 1, err
    return lines[0]


def _would_update(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("would update")]


def test_claude_update_dry_run_refuses_like_the_real_update_when_nothing_is_installed(
    tmp_path: Path, wheel_app, capsys: pytest.CaptureFixture[str]
) -> None:
    mkt = tmp_path / "mkt"
    claude, log = _fake_claude(tmp_path)
    _run(wheel_app, ["update", "--dry-run", "--marketplace", str(mkt), "--claude-bin", str(claude)], exit_code=1)
    captured = capsys.readouterr()
    assert "would" not in captured.out
    dry_error = _error_line(captured.err)

    _run(wheel_app, ["update", "--marketplace", str(mkt), "--claude-bin", str(claude)], exit_code=1)
    assert _error_line(capsys.readouterr().err) == dry_error
    assert _mutating(log) == []


def test_antigravity_update_dry_run_refuses_like_the_real_update_when_not_installed(
    tmp_path: Path, wheel_app, capsys: pytest.CaptureFixture[str]
) -> None:
    agy, log, _ = _fake_agy(tmp_path)
    _run(wheel_app, ["update", "antigravity", "--dry-run", "--agy-bin", str(agy)], exit_code=1)
    captured = capsys.readouterr()
    assert "would" not in captured.out
    dry_error = _error_line(captured.err)

    _run(wheel_app, ["update", "antigravity", "--agy-bin", str(agy)], exit_code=1)
    assert _error_line(capsys.readouterr().err) == dry_error
    assert _mutating(log) == []


def test_update_dry_run_fails_when_claude_is_missing(tmp_path: Path, wheel_app) -> None:
    _run(
        wheel_app,
        ["update", "--dry-run", "--marketplace", str(tmp_path / "mkt"),
         "--claude-bin", str(tmp_path / "no-such-claude")],
        exit_code=1,
    )


def test_update_dry_run_names_a_project_install_at_its_scope(
    tmp_path: Path, wheel_app, capsys: pytest.CaptureFixture[str]
) -> None:
    mkt = tmp_path / "mkt"
    claude, log = _fake_claude(
        tmp_path,
        installed={f"{PLUGIN}@cisternal-local": ("0.9.0+old", "project")},
        marketplaces={"cisternal-local": str(mkt)},
    )
    _run(wheel_app, ["update", "--dry-run", "--marketplace", str(mkt), "--claude-bin", str(claude)])
    lines = _would_update(capsys.readouterr().out)
    assert len(lines) == 1
    assert "scope=project" in lines[0] and "scope=user" not in lines[0]
    assert "0.9.0+old" in lines[0]


def test_update_dry_run_names_one_line_per_install_scope(
    tmp_path: Path, wheel_app, capsys: pytest.CaptureFixture[str]
) -> None:
    mkt = tmp_path / "mkt"
    plugin_id = f"{PLUGIN}@cisternal-local"
    claude, _ = _fake_claude(
        tmp_path,
        installed=[(plugin_id, "0.9.0+a", "user"), (plugin_id, "0.9.0+b", "project"),
                   (plugin_id, "0.9.0+c", "local")],
        marketplaces={"cisternal-local": str(mkt)},
    )
    _run(wheel_app, ["update", "--dry-run", "--marketplace", str(mkt), "--claude-bin", str(claude)])
    lines = _would_update(capsys.readouterr().out)
    assert len(lines) == 3
    for scope, version in (("user", "0.9.0+a"), ("project", "0.9.0+b"), ("local", "0.9.0+c")):
        matching = [line for line in lines if f"scope={scope}" in line]
        assert len(matching) == 1 and version in matching[0]


def test_update_dry_run_refuses_a_conflicting_registration_like_the_real_update(
    tmp_path: Path, wheel_app, capsys: pytest.CaptureFixture[str]
) -> None:
    mkt = tmp_path / "mkt"
    claude, log = _fake_claude(
        tmp_path,
        installed={f"{PLUGIN}@cisternal-local": ("0.9.0+old", "user")},
        marketplaces={"cisternal-local": str(tmp_path / "other")},
    )
    _run(wheel_app, ["update", "--dry-run", "--marketplace", str(mkt), "--claude-bin", str(claude)], exit_code=1)
    captured = capsys.readouterr()
    assert "would" not in captured.out
    dry_error = _error_line(captured.err)

    _run(wheel_app, ["update", "--marketplace", str(mkt), "--claude-bin", str(claude)], exit_code=1)
    assert _error_line(capsys.readouterr().err) == dry_error
    assert _mutating(log) == []


def test_update_dry_run_writes_nothing_and_only_lists(tmp_path: Path, wheel_app) -> None:
    mkt = tmp_path / "mkt"
    claude, log = _fake_claude(
        tmp_path,
        installed={f"{PLUGIN}@cisternal-local": ("0.9.0+old", "user")},
        marketplaces={"cisternal-local": str(mkt)},
    )
    _run(wheel_app, ["update", "--dry-run", "--marketplace", str(mkt), "--claude-bin", str(claude)])
    assert not mkt.exists()
    assert not (tmp_path / "xdg" / "cisternal" / "config.toml").exists()
    calls = _calls(log)
    assert calls and all("list" in call for call in calls)


def test_update_dry_run_with_an_unconfigured_marketplace_writes_no_config(
    tmp_path: Path, wheel_app, capsys: pytest.CaptureFixture[str]
) -> None:
    claude, log = _fake_claude(tmp_path)
    _run(wheel_app, ["update", "--dry-run", "--claude-bin", str(claude)], exit_code=1)
    assert "would write plugin_marketplace" not in capsys.readouterr().out
    assert not (tmp_path / "xdg" / "cisternal" / "config.toml").exists()
    assert _mutating(log) == []


def test_claude_update_dry_run_reports_an_up_to_date_install(
    tmp_path: Path, wheel_app, capsys: pytest.CaptureFixture[str]
) -> None:
    mkt = tmp_path / "mkt"
    first, _ = _fake_claude(tmp_path)
    _run(wheel_app, ["install", "--marketplace", str(mkt), "--claude-bin", str(first)])
    version = _published_version(mkt)

    (tmp_path / "claude_calls.jsonl").unlink()
    claude, log = _fake_claude(
        tmp_path,
        installed={f"{PLUGIN}@cisternal-local": (version, "user")},
        marketplaces={"cisternal-local": str(mkt)},
    )
    _run(wheel_app, ["update", "--dry-run", "--marketplace", str(mkt), "--claude-bin", str(claude)])
    out = capsys.readouterr().out
    assert _would_update(out) == []
    assert f"{PLUGIN}@cisternal-local is already up to date" in out
    assert _mutating(log) == []


def test_install_dry_run_works_without_claude_or_agy(
    tmp_path: Path, wheel_app, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(
        wheel_app,
        ["install", "--dry-run", "--marketplace", str(tmp_path / "mkt"),
         "--claude-bin", str(tmp_path / "no-such-claude")],
    )
    assert f"would install (or update) {PLUGIN}@<marketplace> in Claude Code" in capsys.readouterr().out
    _run(wheel_app, ["install", "antigravity", "--dry-run", "--agy-bin", str(tmp_path / "no-such-agy")])
    assert f"would install (or update) {PLUGIN} in Antigravity" in capsys.readouterr().out
