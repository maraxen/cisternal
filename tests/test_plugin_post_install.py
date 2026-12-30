"""Tests for the lazy scope-aware ``PluginSpec.post_install`` callback."""

from __future__ import annotations

import importlib
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from cisternal.plugin import PostInstallContext

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "manifest_minimal"
FIXTURE_MANIFEST = FIXTURE_ROOT / ".praxia" / "manifest.toml"
PLUGIN = "fixture-plugin"


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    monkeypatch.delenv("CISTERNAL_PLUGIN_MARKETPLACE", raising=False)
    monkeypatch.chdir(tmp_path)


def _make_wheel(tmp_path: Path, pkg: str) -> Path:
    from cisternal.assets.manifest import ManifestAssetSource
    from cisternal.assets.snapshot import dumps_snapshot

    site = tmp_path / "venv" / "lib" / "site-packages"
    (site / pkg).mkdir(parents=True)
    (site / pkg / "__init__.py").write_text("", encoding="utf-8")
    bundle = ManifestAssetSource(FIXTURE_MANIFEST).load().bundle
    (site / pkg / "agent_plugin.json").write_text(dumps_snapshot(bundle), encoding="utf-8")
    return site


def _install_wheel_pkg(tmp_path: Path, pkg: str, monkeypatch: pytest.MonkeyPatch) -> None:
    site = _make_wheel(tmp_path, pkg)
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.delitem(sys.modules, pkg, raising=False)
    importlib.invalidate_caches()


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
    installed: list[tuple[str, str, str]] | None = None,
    marketplaces: dict[str, str] | None = None,
    fail_install: bool = False,
) -> Path:
    plugins = [{"id": i, "version": v, "scope": sc} for i, v, sc in (installed or [])]
    mkts = [{"name": n, "source": "directory", "path": p} for n, p in (marketplaces or {}).items()]
    script = tmp_path / "fake_claude"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if sys.argv[1:4] == ['plugin', 'marketplace', 'list']:\n"
        f"    print(json.dumps({mkts!r}))\n"
        "elif sys.argv[1:3] == ['plugin', 'list']:\n"
        f"    print(json.dumps({plugins!r}))\n"
        "elif sys.argv[1:3] == ['plugin', 'install']:\n"
        f"    if {fail_install!r}:\n"
        "        print('install failed', file=sys.stderr)\n"
        "        sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _fake_agy(
    tmp_path: Path,
    *,
    installed: tuple[str, ...] = (),
    fail_install: bool = False,
) -> Path:
    listing = [{"name": n, "enabled": True} for n in installed]
    script = tmp_path / "fake_agy"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if sys.argv[1:3] == ['plugin', 'list']:\n"
        f"    print(json.dumps({listing!r}))\n"
        "elif sys.argv[1:3] == ['plugin', 'install']:\n"
        f"    if {fail_install!r}:\n"
        "        print('agy install failed', file=sys.stderr)\n"
        "        sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def test_plugin_spec_without_post_install_is_unchanged() -> None:
    import cisternal.plugin as plugin_pkg
    from cisternal.plugin import PluginSpec, PostInstallContext

    assert "PostInstallContext" in plugin_pkg.__all__

    plain = PluginSpec(name="demo", package="demo_pkg")
    with_cb = PluginSpec(name="demo", package="demo_pkg", post_install=lambda _ctx: None)

    assert plain.post_install is None
    assert plain == with_cb
    assert hash(plain) == hash(with_cb)
    assert "post_install" not in repr(with_cb)

    with pytest.raises(FrozenInstanceError):
        setattr(plain, "post_install", lambda _ctx: None)

    ctx = PostInstallContext(
        surface="claude",
        scope="user",
        dry_run=False,
        require_installed=False,
        spec=plain,
    )
    with pytest.raises(FrozenInstanceError):
        setattr(ctx, "scope", "project")


def test_app_creation_info_and_export_never_call_post_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cisternal.plugin import PluginSpec, plugin_app

    _install_wheel_pkg(tmp_path, "fx_noninstall", monkeypatch)
    calls: list[PostInstallContext] = []
    spec = PluginSpec(
        name=PLUGIN,
        package="fx_noninstall",
        version="1.0.0",
        post_install=calls.append,
    )

    app = plugin_app(spec)
    assert calls == []

    _run(app, ["info"])
    assert calls == []

    _run(app, ["export", "cursor", "--out", str(tmp_path / "cursor-out")])
    assert calls == []


@pytest.mark.parametrize("scope", ["user", "project", "local"])
def test_claude_install_live_and_dry_run_call_post_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scope: str,
) -> None:
    from cisternal.plugin import PluginSpec, PostInstallContext, plugin_app

    _install_wheel_pkg(tmp_path, f"fx_cl_{scope}", monkeypatch)
    events: list[tuple[PostInstallContext, str]] = []

    def _cb(ctx: PostInstallContext) -> None:
        events.append((ctx, capsys.readouterr().out))

    spec = PluginSpec(
        name=PLUGIN,
        package=f"fx_cl_{scope}",
        version="1.0.0",
        post_install=_cb,
    )
    app = plugin_app(spec)
    mkt = tmp_path / "mkt"
    claude = _fake_claude(tmp_path)

    _run(
        app,
        ["install", "claude", "--scope", scope, "--dry-run", "--marketplace", str(mkt), "--claude-bin", str(claude)],
    )
    assert len(events) == 1
    dry_ctx, dry_stdout = events[0]
    assert dry_ctx == PostInstallContext(
        surface="claude",
        scope=scope,
        dry_run=True,
        require_installed=False,
        spec=spec,
    )
    assert f"would install (or update) {PLUGIN}@<marketplace> in Claude Code (scope={scope})" in dry_stdout

    events.clear()
    _run(
        app,
        ["install", "claude", "--scope", scope, "--marketplace", str(mkt), "--claude-bin", str(claude)],
    )
    assert len(events) == 1
    live_ctx, live_stdout = events[0]
    assert live_ctx == PostInstallContext(
        surface="claude",
        scope=scope,
        dry_run=False,
        require_installed=False,
        spec=spec,
    )
    assert f"(scope={scope})" in live_stdout


def test_claude_update_live_and_dry_run_call_post_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cisternal.plugin import PluginSpec, PostInstallContext, plugin_app

    _install_wheel_pkg(tmp_path, "fx_cl_upd", monkeypatch)
    calls: list[PostInstallContext] = []
    spec = PluginSpec(
        name=PLUGIN,
        package="fx_cl_upd",
        version="1.0.0",
        post_install=calls.append,
    )
    app = plugin_app(spec)
    mkt = tmp_path / "mkt"
    claude = _fake_claude(
        tmp_path,
        installed=[(f"{PLUGIN}@cisternal-local", "0.9.0+old", "project")],
        marketplaces={"cisternal-local": str(mkt)},
    )

    _run(app, ["update", "claude", "--dry-run", "--marketplace", str(mkt), "--claude-bin", str(claude)])
    assert calls == [
        PostInstallContext(
            surface="claude",
            scope="user",
            dry_run=True,
            require_installed=True,
            spec=spec,
        )
    ]

    calls.clear()
    _run(app, ["update", "claude", "--marketplace", str(mkt), "--claude-bin", str(claude)])
    assert calls == [
        PostInstallContext(
            surface="claude",
            scope="user",
            dry_run=False,
            require_installed=True,
            spec=spec,
        )
    ]


def test_antigravity_install_and_update_live_and_dry_run_call_post_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from cisternal.plugin import PluginSpec, PostInstallContext, plugin_app

    _install_wheel_pkg(tmp_path, "fx_agy", monkeypatch)
    events: list[tuple[PostInstallContext, str]] = []

    def _cb(ctx: PostInstallContext) -> None:
        events.append((ctx, capsys.readouterr().out))

    spec = PluginSpec(
        name=PLUGIN,
        package="fx_agy",
        version="1.0.0",
        post_install=_cb,
    )
    app = plugin_app(spec)

    agy_fresh = _fake_agy(tmp_path)
    _run(app, ["install", "antigravity", "--dry-run", "--agy-bin", str(agy_fresh)])
    _run(app, ["install", "antigravity", "--agy-bin", str(agy_fresh)])

    agy_installed = _fake_agy(tmp_path, installed=(PLUGIN,))
    _run(app, ["update", "antigravity", "--dry-run", "--agy-bin", str(agy_installed)])
    _run(app, ["update", "antigravity", "--agy-bin", str(agy_installed)])

    assert [ctx for ctx, _ in events] == [
        PostInstallContext(
            surface="antigravity", scope="user", dry_run=True, require_installed=False, spec=spec
        ),
        PostInstallContext(
            surface="antigravity", scope="user", dry_run=False, require_installed=False, spec=spec
        ),
        PostInstallContext(
            surface="antigravity", scope="user", dry_run=True, require_installed=True, spec=spec
        ),
        PostInstallContext(
            surface="antigravity", scope="user", dry_run=False, require_installed=True, spec=spec
        ),
    ]
    assert f"would install (or update) {PLUGIN} in Antigravity" in events[0][1]
    assert f"installed {PLUGIN}@1.0.0 in Antigravity" in events[1][1]
    assert f"would update {PLUGIN} in Antigravity" in events[2][1]
    assert f"installed {PLUGIN}@1.0.0 in Antigravity" in events[3][1]


def test_failed_install_or_update_never_calls_post_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cisternal.plugin import PluginSpec, plugin_app

    _install_wheel_pkg(tmp_path, "fx_fail", monkeypatch)
    calls: list[PostInstallContext] = []
    spec = PluginSpec(
        name=PLUGIN,
        package="fx_fail",
        version="1.0.0",
        post_install=calls.append,
    )
    app = plugin_app(spec)
    mkt = tmp_path / "mkt"

    # 1. Unsupported surface
    _run(app, ["install", "cursor", "--marketplace", str(mkt)], exit_code=1)

    # 2. Claude binary fails during `plugin install`
    failing_claude = _fake_claude(tmp_path, fail_install=True)
    _run(app, ["install", "claude", "--marketplace", str(mkt), "--claude-bin", str(failing_claude)], exit_code=1)

    # 3. Claude update when plugin is not installed
    clean_claude = _fake_claude(tmp_path)
    _run(app, ["update", "claude", "--marketplace", str(mkt), "--claude-bin", str(clean_claude)], exit_code=1)

    # 4. Antigravity binary fails during `plugin install`
    failing_agy = _fake_agy(tmp_path, fail_install=True)
    _run(app, ["install", "antigravity", "--agy-bin", str(failing_agy)], exit_code=1)

    # 5. Antigravity update when plugin is not installed
    clean_agy = _fake_agy(tmp_path)
    _run(app, ["update", "antigravity", "--agy-bin", str(clean_agy)], exit_code=1)

    # 6. Disabled marketplace even in dry-run
    monkeypatch.setenv("CISTERNAL_PLUGIN_MARKETPLACE", "none")
    _run(app, ["install", "claude", "--dry-run", "--claude-bin", str(clean_claude)], exit_code=1)

    assert calls == []


def test_post_install_plugin_error_exits_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from cisternal.plugin import PluginError, PluginSpec, plugin_app

    _install_wheel_pkg(tmp_path, "fx_cb_err", monkeypatch)

    def _boom(_ctx: PostInstallContext) -> None:
        raise PluginError("hook wiring failed")

    spec = PluginSpec(name=PLUGIN, package="fx_cb_err", version="1.0.0", post_install=_boom)
    app = plugin_app(spec)
    claude = _fake_claude(tmp_path)

    _run(
        app,
        ["install", "claude", "--marketplace", str(tmp_path / "mkt"), "--claude-bin", str(claude)],
        exit_code=1,
    )
    assert "hook wiring failed" in capsys.readouterr().err


def test_refused_update_dry_run_never_calls_post_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cisternal.plugin import PluginSpec, plugin_app

    _install_wheel_pkg(tmp_path, "fx_dry_refuse", monkeypatch)
    calls: list[PostInstallContext] = []
    spec = PluginSpec(
        name=PLUGIN,
        package="fx_dry_refuse",
        version="1.0.0",
        post_install=calls.append,
    )
    claude = _fake_claude(tmp_path)  # nothing installed: the dry run must refuse
    _run(
        plugin_app(spec),
        ["update", "claude", "--dry-run", "--marketplace", str(tmp_path / "mkt"),
         "--claude-bin", str(claude)],
        exit_code=1,
    )
    assert calls == []
