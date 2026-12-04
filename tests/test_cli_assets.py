"""Tests for AC-M3-8 — CLI asset export.

AC-M3-8:
  - export --import <module> populates the registry in-process and emits files to tmp out dir.
  - Empty registry + no --manifest → ERROR + exit 1 (reversed from the original
    AC-M3-8b "WARNING + exit 0" per issue #28 -- see test_export_empty_registry_errors_and_exits_one).
  - --dry-run prints "path  sha256" lines and writes nothing.
  - import cisternal.cli works without fastmcp installed (fastmcp-free import path).

Note: cyclopts raises SystemExit(0) after successful execution.  All app() calls
are wrapped in ``pytest.raises(SystemExit)`` with an assertion that the exit code is 0.
"""

from __future__ import annotations

import importlib
import inspect
import logging
import sys
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Helpers — write a temp tool module importable via sys.path injection
# ---------------------------------------------------------------------------


def _write_tool_module(tmp_path: Path, module_name: str, *, tool_names: list[str]) -> Path:
    """Write a Python module at tmp_path/<module_name>.py that registers @tool entries.

    Returns the path to the file.  The caller must add tmp_path to sys.path
    before importing.
    """
    lines = ["import cisternal\n"]
    for tool_name in tool_names:
        lines.append(
            f"\n@cisternal.tool\ndef {tool_name}(x: int) -> int:\n"
            f'    """Auto-registered tool {tool_name}."""\n'
            f"    return x\n"
        )
    module_file = tmp_path / f"{module_name}.py"
    module_file.write_text("".join(lines), encoding="utf-8")
    return module_file


def _invoke_app(args: list[str], *, exit_code: int = 0) -> None:
    """Invoke the cisternal CLI app; raise AssertionError on unexpected exit."""
    from cisternal.cli import app

    with pytest.raises(SystemExit) as exc_info:
        app(args)
    assert exc_info.value.code == exit_code, (
        f"Expected exit code {exit_code}; got: {exc_info.value.code}"
    )


# ---------------------------------------------------------------------------
# AC-M3-8a: --import populates registry and emits files
# ---------------------------------------------------------------------------


def test_export_import_populates_registry_and_emits_files(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """--import <module> side-effects fire and result in tool export.

    M13 note: the real Claude Code plugin.json schema has no ``commands``
    key (see ``cisternal.export.claude`` module docstring) — registry-derived
    commands never carry a body (``registry_bundle`` in
    ``cisternal.assets.source`` always sets ``body=""``), so they leave no
    trace in Claude's emitted files either. The "registry got populated"
    signal this test can still check is the absence of the empty-registry
    WARNING (contrast ``test_export_empty_registry_errors_and_exits_one``)
    plus a valid plugin.json with the new (commands-free) shape.
    """
    module_name = "test_tools_for_cli_ac8a"
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    _write_tool_module(tmp_path, module_name, tool_names=["my_cli_tool", "another_cli_tool"])

    sys.path.insert(0, str(tmp_path))
    try:
        sys.modules.pop(module_name, None)
        with caplog.at_level(logging.WARNING, logger="cisternal.cli"):
            _invoke_app(["assets", "export", "--import", module_name, "--out", str(out_dir)])
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop(module_name, None)

    warning_messages = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert not any(
        "empty" in str(m).lower() or "registry" in str(m).lower()
        for m in warning_messages
    ), f"Unexpected empty-registry WARNING with tools registered: {warning_messages}"

    plugin_file = out_dir / ".claude-plugin" / "plugin.json"
    assert plugin_file.exists(), "plugin.json must be written to out dir"

    import json

    manifest = json.loads(plugin_file.read_text(encoding="utf-8"))
    assert "commands" not in manifest, "real plugin.json schema has no commands key"


# ---------------------------------------------------------------------------
# #28: empty registry + no --manifest → ERROR + exit 1
#
# Was AC-M3-8b (empty registry -> WARNING + exit 0) until #28: that behavior
# looked like a successful handoff downstream while silently producing an
# empty bundle. Reversed in favor of a loud failure -- see cli.py's
# _load_export_bundle.
# ---------------------------------------------------------------------------


def test_export_empty_registry_errors_and_exits_one(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Empty registry + no --manifest logs an ERROR to cisternal.cli and exits 1."""
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    # _clear_all_registries autouse fixture ensures registry is empty.
    with caplog.at_level(logging.ERROR, logger="cisternal.cli"):
        _invoke_app(["assets", "export", "--out", str(out_dir)], exit_code=1)

    error_messages = [r.message for r in caplog.records if r.levelno == logging.ERROR]
    assert any(
        "empty" in str(m).lower() and "manifest" in str(m).lower()
        for m in error_messages
    ), f"Expected ERROR about empty registry / missing --manifest; got: {error_messages}"


def test_export_empty_registry_writes_nothing(tmp_path: Path) -> None:
    """An empty registry + no --manifest export must not write any output --
    the whole point of failing loudly is that nothing looks like a completed
    handoff."""
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    _invoke_app(["assets", "export", "--out", str(out_dir)], exit_code=1)

    assert not (out_dir / ".claude-plugin" / "plugin.json").exists()


# ---------------------------------------------------------------------------
# AC-M3-8c: --dry-run prints "path  sha256" and writes nothing
# ---------------------------------------------------------------------------


def test_export_dry_run_prints_path_sha256(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--dry-run prints 'path  sha256' lines and writes nothing."""
    module_name = "test_tools_for_cli_dryrun"
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    _write_tool_module(tmp_path, module_name, tool_names=["dryrun_tool"])

    sys.path.insert(0, str(tmp_path))
    try:
        sys.modules.pop(module_name, None)
        _invoke_app(
            [
                "assets",
                "export",
                "--dry-run",
                "--import",
                module_name,
                "--out",
                str(out_dir),
            ]
        )
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop(module_name, None)

    # No files written.
    all_written = list(out_dir.rglob("*"))
    assert all_written == [], f"--dry-run must write nothing; found: {all_written}"

    # Stdout should have lines of the form "path  sha256".
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert len(lines) >= 1, f"Expected at least one output line; got: {captured.out!r}"
    for line in lines:
        parts = line.split("  ", 1)
        assert len(parts) == 2, f"Expected 'path  sha256' format; got: {line!r}"
        _path_part, sha256_part = parts
        assert len(sha256_part) == 64, f"sha256 should be 64 hex chars; got: {sha256_part!r}"


def test_export_dry_run_empty_registry_writes_nothing(tmp_path: Path) -> None:
    """--dry-run with an empty registry + no --manifest also errors (#28) and
    writes nothing -- the empty-bundle check fires before dry-run/writing
    logic ever runs, so this is true for the same reason regardless of
    --dry-run."""
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    _invoke_app(["assets", "export", "--dry-run", "--out", str(out_dir)], exit_code=1)

    all_written = list(out_dir.rglob("*"))
    assert all_written == [], f"--dry-run must write nothing; found: {all_written}"


# ---------------------------------------------------------------------------
# AC-M3-8d: --name and --version flags set bundle metadata
# ---------------------------------------------------------------------------


def test_export_custom_name_and_version(tmp_path: Path) -> None:
    """--name and --version set the bundle metadata fields.

    Registers a tool via --import first: this test's purpose is orthogonal
    to registry content, but an empty registry now errors (#28) rather than
    silently exporting metadata-only, so it needs *something* registered to
    reach the metadata-override logic being tested.
    """
    module_name = "test_tools_for_cli_ac8d"
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    _write_tool_module(tmp_path, module_name, tool_names=["name_version_tool"])

    sys.path.insert(0, str(tmp_path))
    try:
        sys.modules.pop(module_name, None)
        _invoke_app(
            [
                "assets",
                "export",
                "--import",
                module_name,
                "--name",
                "custom-plugin",
                "--version",
                "9.9.9",
                "--out",
                str(out_dir),
            ]
        )
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop(module_name, None)

    import json

    manifest = json.loads(
        (out_dir / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
    )
    assert manifest["name"] == "custom-plugin"
    assert manifest["version"] == "9.9.9"


# ---------------------------------------------------------------------------
# AC-M3-8e: cisternal.cli importable (M4 fastmcp-free path)
# ---------------------------------------------------------------------------


def test_cli_module_has_no_top_level_fastmcp_import() -> None:
    """cisternal.cli must not import fastmcp at the top level (M4 fastmcp-free path)."""
    import cisternal.cli as _cli_mod

    source = inspect.getsource(_cli_mod)
    lines = source.splitlines()

    # Identify top-level (non-indented) import lines that reference fastmcp.
    top_level_fastmcp_imports = [
        line
        for line in lines
        if line and not line[0].isspace()
        and (line.strip().startswith("import fastmcp") or line.strip().startswith("from fastmcp"))
    ]

    assert top_level_fastmcp_imports == [], (
        f"cisternal.cli must not have top-level fastmcp imports; found: {top_level_fastmcp_imports}"
    )


def test_cli_importable_without_fastmcp() -> None:
    """import cisternal.cli must succeed (verified by import in-process)."""
    mod = importlib.import_module("cisternal.cli")
    assert hasattr(mod, "app"), "cisternal.cli must export 'app'"


@pytest.mark.parametrize(
    "module_name",
    [
        "cisternal.cli",
        "cisternal.export.antigravity",
        "cisternal.export.base",
        "cisternal.export.claude",
        "cisternal.export.copilot",
        "cisternal.export.cursor",
        "cisternal.export.hook_smoke",
        "cisternal.export.hooks",
        "cisternal.export.jcode",
        "cisternal.export.marketplace",
        "cisternal.export.opencode",
        "cisternal.export.pi",
        "cisternal.export.registry",
        "cisternal.export.sink",
        "cisternal.export.write",
        "cisternal.plugin.app",
        "cisternal.assets.bridge",
        "cisternal.assets.bundle",
        "cisternal.assets.capability",
        "cisternal.assets.composite",
        "cisternal.assets.inspect_json",
        "cisternal.assets.load",
        "cisternal.assets.manifest",
        "cisternal.assets.manifest_extensions",
        "cisternal.assets.protocol",
        "cisternal.assets.source",
        "cisternal.assets.spec",
        "cisternal.assets.validate_golden",
    ],
)

def test_modules_importable_with_fastmcp_masked(
    module_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spec M4: verify module imports succeed even when fastmcp is not installed.

    Forcing a fresh import has TWO places that need restoring afterward, not
    one -- a bare `sys.modules.pop()` (or even `monkeypatch.delitem` on just
    `sys.modules`) permanently orphans other code's already-bound references:

    1. `sys.modules[module_name]` itself -- reverted via monkeypatch.delitem,
       which correctly restores the dict entry at teardown.
    2. The PARENT package's submodule attribute (e.g. `cisternal.export`'s
       own `.registry` attribute) -- import machinery sets this as a side
       effect of every import, and monkeypatch.delitem on `sys.modules`
       does NOT touch it. This matters because `monkeypatch.setattr` on a
       dotted string path (used throughout test_export_registry.py) resolves
       its target via ATTRIBUTE WALKING from the top-level package
       (`_pytest.monkeypatch.resolve`: `__import__("cisternal")` then
       `getattr(.., "export")` then `getattr(.., "registry")`) -- it never
       consults `sys.modules` directly. Left unreverted, that attribute
       keeps pointing at this test's orphaned fresh module forever after,
       so later `monkeypatch.setattr("cisternal.export.registry.X", ...)`
       calls silently patch a module nothing else references, while
       already-imported code (e.g. `from cisternal.export.registry import
       get_emitter`, bound at test_export_registry.py's own collection
       time) keeps using the stale, unpatched original -- a real,
       hard-to-diagnose cross-file test-isolation bug, only visible when
       running the full suite (confirmed by isolating it to this exact
       mechanism with a minimal repro).
    """
    import sys

    monkeypatch.setitem(sys.modules, "fastmcp", None)
    monkeypatch.setitem(sys.modules, "fastmcp.server", None)
    monkeypatch.setitem(sys.modules, "fastmcp.server.middleware", None)

    parent_name, _, submodule_attr = module_name.rpartition(".")
    parent = sys.modules.get(parent_name) if parent_name else None
    original_attr = getattr(parent, submodule_attr, None) if parent is not None else None

    # Force fresh import; the sys.modules entry is restored at teardown.
    monkeypatch.delitem(sys.modules, module_name, raising=False)
    mod = importlib.import_module(module_name)
    assert mod is not None

    if parent is not None and original_attr is not None:
        # Plain setattr, NOT monkeypatch.setattr: this restoration must be
        # permanent. monkeypatch.setattr would instead schedule ITS OWN
        # teardown to revert back to whatever was present at the moment of
        # this call -- the orphaned fresh module -- undoing the fix.
        setattr(parent, submodule_attr, original_attr)


# ---------------------------------------------------------------------------
# #3838: `cisternal assets install` smoke-checks bundled hooks before writing
# ---------------------------------------------------------------------------


def _write_install_manifest_with_hook(tmp_path: Path, script_body: str) -> tuple[Path, Path]:
    """Create a minimal plugin root with [plugin.marketplace] and a bundled Claude hook.

    Returns (manifest_path, fake_claude_bin).
    """
    plugin_root = tmp_path / "pkg"
    (plugin_root / ".praxia").mkdir(parents=True)
    (plugin_root / "hooks").mkdir(parents=True)
    (plugin_root / "hooks" / "guard.py").write_text(script_body, encoding="utf-8")

    manifest = plugin_root / ".praxia" / "manifest.toml"
    manifest.write_text(
        '[plugin]\n'
        'name = "demo-plugin"\n'
        'version = "1.0.0"\n'
        '\n'
        '[plugin.marketplace]\n'
        'name = "demo-marketplace"\n'
        '\n'
        '[[plugin.hook_specs]]\n'
        'event = "PreToolUse"\n'
        'matcher = "Bash"\n'
        'script = "guard.py"\n'
        'path = "hooks/guard.py"\n'
        'surfaces = ["claude"]\n',
        encoding="utf-8",
    )

    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys\n"
        "log = pathlib.Path(os.environ['FAKE_CLAUDE_LOG'])\n"
        "with log.open('a', encoding='utf-8') as fh:\n"
        "    fh.write(' '.join(sys.argv[1:]) + '\\n')\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    return manifest, fake_claude


def test_assets_install_refuses_failing_hook_before_writing_or_invoking_claude(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad_hook = (
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "sys.stdin.read()\n"
        "print(json.dumps({'decision': 'allow'}))\n"
    )
    manifest, fake_claude = _write_install_manifest_with_hook(tmp_path, bad_hook)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    sentinel = out_dir / "existing.txt"
    sentinel.write_text("keep me\n", encoding="utf-8")
    claude_log = tmp_path / "claude.log"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(claude_log))

    with caplog.at_level(logging.ERROR, logger="cisternal.cli"):
        _invoke_app(
            [
                "assets",
                "install",
                "--manifest",
                str(manifest),
                "--out",
                str(out_dir),
                "--claude-bin",
                str(fake_claude),
            ],
            exit_code=1,
        )

    assert list(out_dir.rglob("*")) == [sentinel], "failing hook smoke-check must leave --out untouched"
    assert sentinel.read_text(encoding="utf-8") == "keep me\n"
    assert not claude_log.exists(), "failing hook smoke-check must not invoke claude"
    error_messages = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("failing hook" in m and "guard.py" in m for m in error_messages), error_messages


def test_assets_install_fails_closed_when_staging_write_bundle_drops_hooks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    good_hook = (
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "sys.stdin.read()\n"
        "print('{}')\n"
    )
    manifest, fake_claude = _write_install_manifest_with_hook(tmp_path, good_hook)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    sentinel = out_dir / "existing.txt"
    sentinel.write_text("keep me\n", encoding="utf-8")
    claude_log = tmp_path / "claude.log"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(claude_log))

    import cisternal.export.write as write_module
    from cisternal.export.write import WriteResult

    real_write_bundle = write_module.write_bundle

    def _drop_hooks_in_staging(files, out, *, dry_run=False):  # noqa: ANN001, ANN202
        if out.resolve() != out_dir.resolve():
            # Simulate ENOSPC / partial write in staging dropping hooks/hooks.json
            filtered = {k: v for k, v in files.items() if not k.startswith("hooks/")}
            real_write_bundle(filtered, out, dry_run=dry_run)
            return WriteResult(files=(), dry_run=dry_run)
        return real_write_bundle(files, out, dry_run=dry_run)

    monkeypatch.setattr(write_module, "write_bundle", _drop_hooks_in_staging)

    with caplog.at_level(logging.ERROR, logger="cisternal.cli"):
        _invoke_app(
            [
                "assets",
                "install",
                "--manifest",
                str(manifest),
                "--out",
                str(out_dir),
                "--claude-bin",
                str(fake_claude),
            ],
            exit_code=1,
        )

    assert list(out_dir.rglob("*")) == [sentinel]
    assert sentinel.read_text(encoding="utf-8") == "keep me\n"
    assert not claude_log.exists()
    error_messages = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("materialize" in m for m in error_messages), error_messages


def test_assets_install_passes_valid_bundled_hook_and_installs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good_hook = (
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "payload = json.loads(sys.stdin.read())\n"
        "assert payload.get('hook_event_name') == 'PreToolUse'\n"
        "print('{}')\n"
    )
    manifest, fake_claude = _write_install_manifest_with_hook(tmp_path, good_hook)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    claude_log = tmp_path / "claude.log"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(claude_log))

    _invoke_app(
        [
            "assets",
            "install",
            "--manifest",
            str(manifest),
            "--out",
            str(out_dir),
            "--claude-bin",
            str(fake_claude),
        ],
        exit_code=0,
    )

    assert (out_dir / ".claude-plugin" / "plugin.json").is_file()
    assert (out_dir / ".claude-plugin" / "marketplace.json").is_file()
    assert (out_dir / "hooks" / "scripts" / "guard.py").is_file()
    assert claude_log.read_text(encoding="utf-8").splitlines() == [
        f"plugin marketplace add {out_dir.resolve()}",
        "plugin install demo-plugin@demo-marketplace --scope project",
    ]


