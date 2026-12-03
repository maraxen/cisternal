"""Tests for bundled PreToolUse hook smoke checks and install gating."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from cisternal.assets.bundle import AssetBundle, BundleMetadata, HookSpecAsset
from cisternal.export import (
    AntigravityEmitter,
    benign_pretool_envelope,
    smoke_check_hooks,
    validate_allow_output,
    write_bundle,
)
from cisternal.plugin.app import PluginError, antigravity_install, claude_install
from cisternal.plugin.repo import repo_bundle_files, write_repo_bundle
from cisternal.plugin.shared import publish_bundle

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

_CLAUDE_MODERN_DENY_SCRIPT = (
    f"#!{sys.executable}\n"
    "import json, sys\n"
    "sys.stdin.read()\n"
    "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny'}}))\n"
)


def _bundle_with_script(script_body: str, *, matcher: str = "Bash") -> AssetBundle:
    return AssetBundle(
        metadata=BundleMetadata(name="demo", version="0.1.0", description="Demo"),
        hook_specs=(
            HookSpecAsset(
                event="PreToolUse",
                matcher=matcher,
                script="guard.py",
                content=script_body,
            ),
        ),
    )


def test_benign_pretool_envelope_matchers_and_shapes() -> None:
    agy = benign_pretool_envelope("antigravity", "run_command|view_file", cwd="/ws")
    assert agy["hookEventName"] == "PreToolUse"
    assert agy["conversationId"] == "smoke-check"
    assert agy["workspacePaths"] == ["/ws"]
    assert agy["toolCall"]["name"] == "run_command"
    assert agy["toolCall"]["args"] == {"CommandLine": "echo ok"}

    for wc in ("*", ".*"):
        assert benign_pretool_envelope("antigravity", wc)["toolCall"]["name"] == "run_command"
        assert benign_pretool_envelope("claude", wc)["tool_name"] == "Bash"
        assert benign_pretool_envelope("cursor", wc)["hook_event_name"] == "beforeShellExecution"

    claude = benign_pretool_envelope("claude", "Bash|Edit", cwd="/ws")
    assert claude["hook_event_name"] == "PreToolUse"
    assert claude["session_id"] == "smoke-check"
    assert claude["cwd"] == "/ws"
    assert claude["tool_name"] == "Bash"
    assert claude["tool_input"] == {"command": "echo ok"}

    with pytest.raises(ValueError, match="unsupported"):
        benign_pretool_envelope("unknown-surface", "Bash")


def test_validate_allow_output_surfaces() -> None:
    assert validate_allow_output("antigravity", 0, '{"decision": "allow"}\n', "") is None
    assert validate_allow_output("antigravity", 0, '{"decision": "ask"}\n', "") is None
    assert validate_allow_output("antigravity", 0, '{"decision": "force_ask"}\n', "") is None
    err_empty = validate_allow_output("antigravity", 0, "{}\n", "")
    assert err_empty is not None and "invalid Antigravity decision" in err_empty
    err_unhashable = validate_allow_output("antigravity", 0, '{"decision": ["allow"]}\n', "")
    assert err_unhashable is not None and "invalid Antigravity decision" in err_unhashable
    assert validate_allow_output("antigravity", 126, "", "Permission denied") is not None

    assert validate_allow_output("claude", 0, "{}\n", "") is None
    assert validate_allow_output("claude", 0, "", "") is None
    assert validate_allow_output("claude", 0, '{"decision": "approve"}\n', "") is None
    assert validate_allow_output(
        "claude", 0, '{"hookSpecificOutput": {"permissionDecision": "allow"}}\n', ""
    ) is None
    assert validate_allow_output("claude", 0, '{"decision": "allow"}\n', "") is not None
    assert validate_allow_output("claude", 0, '{"decision": "deny"}\n', "") is not None
    assert validate_allow_output("claude", 0, '{"decision": 123}\n', "") is not None
    assert validate_allow_output("claude", 0, '{"continue": false}\n', "") is not None
    assert (
        validate_allow_output(
            "claude",
            0,
            '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"}}\n',
            "",
        )
        is not None
    )
    assert validate_allow_output("claude", 2, '{"decision": "block"}', "") is not None

    assert validate_allow_output("cursor", 0, '{"permission": "allow"}\n', "") is None
    assert validate_allow_output("cursor", 0, '{"permission": "deny"}\n', "") is not None
    assert validate_allow_output("cursor", 0, '{"continue": false}\n', "") is not None


def test_smoke_check_missing_exec_bit_and_unknown_surface(tmp_path: Path) -> None:
    bundle = _bundle_with_script(_AGY_ALLOW_SCRIPT)
    agy_dir = tmp_path / "agy"
    write_bundle(AntigravityEmitter().emit(bundle), agy_dir)
    script = agy_dir / "scripts" / "guard.py"
    script.chmod(0o644)

    problems = smoke_check_hooks(agy_dir, "antigravity")
    assert len(problems) == 1
    assert "not executable" in problems[0]

    with pytest.raises(ValueError, match="unsupported"):
        smoke_check_hooks(agy_dir, "nonexistent")


def test_smoke_check_rejects_shell_injection_uncontained_and_bad_quoting(tmp_path: Path) -> None:
    bundle = _bundle_with_script(_AGY_ALLOW_SCRIPT)
    agy_dir = tmp_path / "agy"
    write_bundle(AntigravityEmitter().emit(bundle), agy_dir)
    sentinel = tmp_path / "pwned"

    for evil_cmd in (
        f"echo pwned > {sentinel} ; ./scripts/guard.py",
        "../../outside.sh ./scripts/guard.py",
        '"./scripts/unclosed.py',
        "./scripts/../../outside.py",
        "./scripts/bad\x00.py",
    ):
        (agy_dir / "hooks.json").write_text(
            json.dumps({
                "demo": {
                    "PreToolUse": [
                        {"matcher": "run_command", "hooks": [{"type": "command", "command": evil_cmd}]}
                    ]
                }
            }),
            encoding="utf-8",
        )
        problems = smoke_check_hooks(agy_dir, "antigravity")
        assert len(problems) == 1, f"expected refusal for {evil_cmd!r}"
        assert not sentinel.exists()


def test_smoke_check_handles_malformed_json_types_and_non_utf8(tmp_path: Path) -> None:
    agy_dir = tmp_path / "agy"
    (agy_dir / "scripts").mkdir(parents=True)
    non_utf8 = agy_dir / "scripts" / "raw.py"
    non_utf8.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(b'\\xff\\xfe\\n')\n",
        encoding="utf-8",
    )
    non_utf8.chmod(0o755)
    (agy_dir / "hooks.json").write_text(
        json.dumps({
            "demo": {
                "PreToolUse": [
                    {"matcher": "run_command", "hooks": [{"type": "command", "command": "./scripts/raw.py"}]},
                    {"matcher": "run_command", "hooks": 123},
                ]
            }
        }),
        encoding="utf-8",
    )
    problems = smoke_check_hooks(agy_dir, "antigravity")
    assert len(problems) == 2

    # External non-bundled commands are ignored safely.
    (agy_dir / "hooks.json").write_text(
        json.dumps({
            "demo": {
                "PreToolUse": [
                    {"matcher": "run_command", "hooks": [{"type": "command", "command": "cisternal-hook pre"}]}
                ]
            }
        }),
        encoding="utf-8",
    )
    assert smoke_check_hooks(agy_dir, "antigravity") == []


def test_smoke_check_cwd_env_isolation_and_interpreter_mode(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", "/wrong/root")
    monkeypatch.setenv("PRAXIA_HOOK_SURFACE", "claude")

    # Interpreter invocation on a non-+x script succeeds when contained.
    agy_dir = tmp_path / "agy"
    (agy_dir / "scripts").mkdir(parents=True)
    guard = agy_dir / "scripts" / "guard.py"
    guard.write_text(
        "import json, os\n"
        "assert 'CLAUDE_PLUGIN_ROOT' not in os.environ\n"
        "assert os.environ.get('PLUGIN_ROOT') == os.getcwd()\n"
        "print(json.dumps({'decision': 'allow'}))\n",
        encoding="utf-8",
    )
    guard.chmod(0o644)
    (agy_dir / "hooks.json").write_text(
        json.dumps({
            "demo": {
                "PreToolUse": [
                    {"matcher": "run_command|view_file", "hooks": [{"type": "command", "command": f"{sys.executable} ./scripts/guard.py"}]}
                ]
            }
        }),
        encoding="utf-8",
    )
    # Use python3 token name matched by _INTERPRETER_CMDS
    (agy_dir / "hooks.json").write_text(
        json.dumps({
            "demo": {
                "PreToolUse": [
                    {"matcher": "run_command|view_file", "hooks": [{"type": "command", "command": "python3 ./scripts/guard.py"}]}
                ]
            }
        }),
        encoding="utf-8",
    )
    assert smoke_check_hooks(agy_dir, "antigravity") == []

    # Claude bundle runs in a separate workspace cwd (so relative ./hooks/scripts/ is refused).
    claude_dir = tmp_path / "claude"
    (claude_dir / "hooks" / "scripts").mkdir(parents=True)
    c_guard = claude_dir / "hooks" / "scripts" / "guard.py"
    c_guard.write_text(
        f"#!{sys.executable}\n"
        "import json, os\n"
        "assert os.getcwd() != os.environ['CLAUDE_PLUGIN_ROOT']\n"
        "assert 'PLUGIN_ROOT' not in os.environ\n"
        "print('{}')\n",
        encoding="utf-8",
    )
    c_guard.chmod(0o755)
    (claude_dir / "hooks" / "hooks.json").write_text(
        json.dumps({
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash|Edit",
                        "hooks": [{"type": "command", "command": '"${CLAUDE_PLUGIN_ROOT}"/hooks/scripts/guard.py'}],
                    }
                ]
            }
        }),
        encoding="utf-8",
    )
    assert smoke_check_hooks(claude_dir, "claude") == []


def test_smoke_check_cursor_surface_and_timeout_cleanup(tmp_path: Path) -> None:
    cursor_dir = tmp_path / "cursor"
    (cursor_dir / ".cursor" / "hooks").mkdir(parents=True)
    c_hook = cursor_dir / ".cursor" / "hooks" / "guard.py"
    c_hook.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\njson.loads(sys.stdin.read())\nprint(json.dumps({'permission': 'deny'}))\n",
        encoding="utf-8",
    )
    c_hook.chmod(0o755)
    (cursor_dir / ".cursor" / "hooks.json").write_text(
        json.dumps({"version": 1, "hooks": {"beforeShellExecution": [{"command": "./.cursor/hooks/guard.py"}]}}),
        encoding="utf-8",
    )
    problems = smoke_check_hooks(cursor_dir, "cursor")
    assert len(problems) == 1
    assert "blocked/invalid Cursor permission" in problems[0]

    # Timeout cleans up subprocess cleanly without hanging.
    sleep_dir = tmp_path / "sleep"
    (sleep_dir / "scripts").mkdir(parents=True)
    shook = sleep_dir / "scripts" / "hang.py"
    shook.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8")
    shook.chmod(0o755)
    (sleep_dir / "hooks.json").write_text(
        json.dumps({
            "demo": {
                "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": "./scripts/hang.py"}]}]
            }
        }),
        encoding="utf-8",
    )
    t_problems = smoke_check_hooks(sleep_dir, "antigravity", timeout=0.2)
    assert len(t_problems) == 1
    assert "smoke run failed" in t_problems[0]


def test_antigravity_install_stages_clean_without_pycache(tmp_path: Path) -> None:
    # A hook importing a sibling .py resource creates __pycache__ during smoke run,
    # which must not leak into the directory passed to `agy plugin install`.
    captured_files: list[str] = []

    def fake_cli(argv: list[str]):
        if argv[1:3] == ["plugin", "install"]:
            root = Path(argv[3])
            captured_files.extend(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        raise AssertionError(f"unexpected argv: {argv}")

    bundle = AssetBundle(
        metadata=BundleMetadata(name="demo", version="0.1.0", description="Demo"),
        hook_specs=(
            HookSpecAsset(
                event="PreToolUse",
                matcher="Bash",
                script="guard.py",
                content=(
                    f"#!{sys.executable}\n"
                    "import helper\n"
                    "helper.ok()\n"
                ),
                resources=(("helper.py", "import json\ndef ok(): print(json.dumps({'decision': 'allow'}))\n"),),
            ),
        ),
    )
    with patch("cisternal.plugin.app._cli", side_effect=fake_cli):
        antigravity_install(bundle, agy_bin="agy", require_installed=False)
    assert any(f.endswith("scripts/guard.py") for f in captured_files)
    assert not any("__pycache__" in f or f.endswith(".pyc") for f in captured_files)


def test_install_publish_and_repo_bundle_refuse_broken_hooks(tmp_path: Path) -> None:
    called: list[list[str]] = []

    def fake_cli(argv: list[str]):
        called.append(argv)
        raise AssertionError("agy must not be called when hook smoke check fails")

    with patch("cisternal.plugin.app._cli", side_effect=fake_cli):
        with pytest.raises(PluginError, match="failing hook"):
            antigravity_install(_bundle_with_script(_CLAUDE_ONLY_ALLOW_SCRIPT), agy_bin="agy", require_installed=False)
    assert called == []

    marketplace = tmp_path / "mkt"
    marketplace.mkdir()
    bad_bundle = _bundle_with_script(_CLAUDE_MODERN_DENY_SCRIPT)
    with (
        patch("cisternal.plugin.app._marketplace_is_registered", return_value=True),
        patch("cisternal.plugin.shared.installed_entries", return_value=[]),
        patch("cisternal.plugin.shared.publish_bundle") as mock_publish,
    ):
        with pytest.raises(PluginError, match="failing hook"):
            claude_install(
                bad_bundle,
                {"plugin": "demo"},
                marketplace=marketplace,
                scope="user",
                claude_bin="claude",
                require_installed=False,
            )
    mock_publish.assert_not_called()

    # Direct publish_bundle and write_repo_bundle callers are also gated.
    with pytest.raises(RuntimeError, match="failing hook"):
        publish_bundle(_bundle_with_script(_CLAUDE_BAD_ALLOW_SCRIPT), marketplace=marketplace, source={"plugin": "demo"})

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _, repo_files = repo_bundle_files(bad_bundle)
    with pytest.raises(RuntimeError, match="failing hook"):
        write_repo_bundle(repo_root, repo_files)
