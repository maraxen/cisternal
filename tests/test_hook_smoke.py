"""Tests for bundled PreToolUse hook smoke checks and install gating."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from cisternal.assets.bundle import AssetBundle, BundleMetadata, HookSpecAsset
from cisternal.export import (
    AntigravityEmitter,
    ClaudeEmitter,
    benign_pretool_envelope,
    smoke_check_hooks,
    validate_allow_output,
    write_bundle,
)
from cisternal.plugin.app import PluginError, antigravity_install, claude_install

_AGY_ALLOW_SCRIPT = (
    f"#!{sys.executable}\n"
    "import json, sys\n"
    "payload = json.loads(sys.stdin.read())\n"
    "if 'toolCall' in payload and payload['toolCall'].get('name') == 'run_command':\n"
    "    print(json.dumps({'decision': 'allow'}))\n"
    "else:\n"
    "    print('{}')\n"
)

_CLAUDE_ONLY_ALLOW_SCRIPT = (
    f"#!{sys.executable}\n"
    "import json, sys\n"
    "sys.stdin.read()\n"
    "print('{}')\n"
)

_CLAUDE_BAD_ALLOW_SCRIPT = (
    f"#!{sys.executable}\n"
    "import json, sys\n"
    "sys.stdin.read()\n"
    "print(json.dumps({'decision': 'allow'}))\n"
)


def _bundle_with_script(script_body: str) -> AssetBundle:
    return AssetBundle(
        metadata=BundleMetadata(name="demo", version="0.1.0", description="Demo"),
        hook_specs=(
            HookSpecAsset(
                event="PreToolUse",
                matcher="Bash",
                script="guard.py",
                content=script_body,
            ),
        ),
    )


def test_benign_pretool_envelope_shapes() -> None:
    agy = benign_pretool_envelope("antigravity", "run_command")
    assert agy == {"toolCall": {"name": "run_command", "args": {"CommandLine": "echo ok"}}}

    claude = benign_pretool_envelope("claude", "Bash")
    assert claude == {"tool_name": "Bash", "tool_input": {"command": "echo ok"}}


def test_validate_allow_output_surfaces() -> None:
    assert validate_allow_output("antigravity", 0, '{"decision": "allow"}\n', "") is None
    assert validate_allow_output("antigravity", 0, '{"decision": "ask"}\n', "") is None
    err_empty = validate_allow_output("antigravity", 0, "{}\n", "")
    assert err_empty is not None and "invalid Antigravity decision" in err_empty
    assert validate_allow_output("antigravity", 126, "", "Permission denied") is not None

    assert validate_allow_output("claude", 0, "{}\n", "") is None
    assert validate_allow_output("claude", 0, "", "") is None
    err_claude_allow = validate_allow_output("claude", 0, '{"decision": "allow"}\n', "")
    assert err_claude_allow is not None and "invalid Claude" in err_claude_allow
    assert validate_allow_output("claude", 2, '{"decision": "block"}', "") is not None


def test_smoke_check_missing_exec_bit_fails(tmp_path: Path) -> None:
    bundle = _bundle_with_script(_AGY_ALLOW_SCRIPT)
    agy_dir = tmp_path / "agy"
    write_bundle(AntigravityEmitter().emit(bundle), agy_dir)
    script = agy_dir / "scripts" / "guard.py"
    script.chmod(0o644)

    problems = smoke_check_hooks(agy_dir, "antigravity")
    assert len(problems) == 1
    assert "not executable" in problems[0]


def test_smoke_check_rejects_claude_shape_on_antigravity(tmp_path: Path) -> None:
    bundle = _bundle_with_script(_CLAUDE_ONLY_ALLOW_SCRIPT)
    agy_dir = tmp_path / "agy"
    write_bundle(AntigravityEmitter().emit(bundle), agy_dir)

    problems = smoke_check_hooks(agy_dir, "antigravity")
    assert len(problems) == 1
    assert "invalid Antigravity decision" in problems[0]


def test_smoke_check_passes_valid_antigravity_and_claude_bundles(tmp_path: Path, monkeypatch) -> None:
    # Ensure caller's PRAXIA_HOOK_SURFACE does not mask real envelope detection.
    monkeypatch.setenv("PRAXIA_HOOK_SURFACE", "claude")

    agy_dir = tmp_path / "agy"
    write_bundle(AntigravityEmitter().emit(_bundle_with_script(_AGY_ALLOW_SCRIPT)), agy_dir)
    assert smoke_check_hooks(agy_dir, "antigravity") == []

    claude_dir = tmp_path / "claude"
    write_bundle(ClaudeEmitter().emit(_bundle_with_script(_CLAUDE_ONLY_ALLOW_SCRIPT)), claude_dir)
    assert smoke_check_hooks(claude_dir, "claude") == []


def test_antigravity_install_refuses_broken_hook_before_calling_agy(tmp_path: Path) -> None:
    called: list[list[str]] = []

    def fake_cli(argv: list[str]):
        called.append(argv)
        raise AssertionError("agy must not be called when hook smoke check fails")

    bundle = _bundle_with_script(_CLAUDE_ONLY_ALLOW_SCRIPT)
    with patch("cisternal.plugin.app._cli", side_effect=fake_cli):
        with pytest.raises(PluginError, match="failing hook"):
            antigravity_install(bundle, agy_bin="agy", require_installed=False)
    assert called == []


def test_claude_install_refuses_broken_hook_before_publishing(tmp_path: Path) -> None:
    marketplace = tmp_path / "mkt"
    marketplace.mkdir()
    bundle = _bundle_with_script(_CLAUDE_BAD_ALLOW_SCRIPT)

    with (
        patch("cisternal.plugin.app._marketplace_is_registered", return_value=True),
        patch("cisternal.plugin.shared.installed_entries", return_value=[]),
        patch("cisternal.plugin.shared.publish_bundle") as mock_publish,
    ):
        with pytest.raises(PluginError, match="failing hook"):
            claude_install(
                bundle,
                {"plugin": "demo"},
                marketplace=marketplace,
                scope="user",
                claude_bin="claude",
                require_installed=False,
            )
    mock_publish.assert_not_called()
