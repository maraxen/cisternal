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

    for matcher in ("Bash", "Bash|Edit", "*", ".*"):
        agy_m = benign_pretool_envelope("antigravity", matcher)
        assert agy_m["toolCall"]["name"] == "run_command"
        assert agy_m["toolCall"]["args"] == {"CommandLine": "echo ok"}

    assert benign_pretool_envelope("antigravity", "(Write|Edit)")["toolCall"]["name"] == "Write"
    assert benign_pretool_envelope("antigravity", "mcp__.*")["toolCall"]["name"] == "mcp__sample"

    for wc in ("*", ".*"):
        assert benign_pretool_envelope("claude", wc)["tool_name"] == "Bash"
        assert benign_pretool_envelope("cursor", wc)["hook_event_name"] == "beforeShellExecution"

    cursor_bash = benign_pretool_envelope("cursor", "Bash", event="beforeShellExecution")
    assert cursor_bash["hook_event_name"] == "beforeShellExecution"
    assert cursor_bash["command"] == "echo ok"

    for matcher, expected_tool in (
        ("Shell", "Shell"),
        ("*", "Shell"),
        (".*", "Shell"),
        ("Bash", "Bash"),
        ("Write|Bash", "Bash"),
    ):
        cursor_pre = benign_pretool_envelope("cursor", matcher, event="preToolUse", cwd="/ws")
        assert cursor_pre["hook_event_name"] == "preToolUse"
        assert cursor_pre["tool_name"] == expected_tool
        assert cursor_pre["tool_input"] == {"command": "echo ok"}
        assert cursor_pre["cwd"] == "/ws"
        assert cursor_pre["workspace_roots"] == ["/ws"]

    cursor_write = benign_pretool_envelope("cursor", "Write", event="preToolUse", cwd="/ws")
    assert cursor_write["hook_event_name"] == "preToolUse"
    assert cursor_write["tool_name"] == "Write"
    assert cursor_write["tool_input"] == {}

    for bad_event in ("", "PreToolUse", "beforeMCPExecution", "typo"):
        with pytest.raises(ValueError, match="unsupported Cursor smoke-check event"):
            benign_pretool_envelope("cursor", "Shell", event=bad_event)
    for bad_non_cursor in ("", "preToolUse", "beforeShellExecution"):
        with pytest.raises(ValueError, match="unsupported"):
            benign_pretool_envelope("claude", "Bash", event=bad_non_cursor)
        with pytest.raises(ValueError, match="unsupported"):
            benign_pretool_envelope("antigravity", "run_command", event=bad_non_cursor)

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
    assert validate_allow_output("cursor", 0, '{"permission": "ask"}\n', "") is None
    assert validate_allow_output("cursor", 0, '{"decision": "allow"}\n', "") is None
    assert validate_allow_output("cursor", 0, '{"decision": "ask"}\n', "") is None
    assert validate_allow_output("cursor", 0, '{"permission": "deny"}\n', "") is not None
    assert validate_allow_output("cursor", 0, '{"permission": ""}\n', "") is not None
    assert validate_allow_output("cursor", 0, '{"permission": "block"}\n', "") is not None
    assert validate_allow_output("cursor", 0, '{"permission": 123}\n', "") is not None
    assert validate_allow_output("cursor", 0, '{"decision": "deny"}\n', "") is not None
    assert validate_allow_output("cursor", 0, '{"decision": "block"}\n', "") is not None
    assert validate_allow_output("cursor", 0, '{"decision": ""}\n', "") is not None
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
        f'echo pwned > {sentinel} ; ./"scripts"/guard.py',
        f'echo pwned > {sentinel};./"scripts"/guard.py',
        'echo pwned; ./"scripts/unclosed.py',
        "../../outside.sh ./scripts/guard.py",
        '"./scripts/unclosed.py',
        "./scripts/../../outside.py",
        "./scripts/bad\x00.py",
        "././scripts/guard.py",
        ".//scripts//guard.py",
        r'PATH=/evil ./\scripts/guard.py',
        'PATH=/evil ./"scripts"/guard.py',
        'env -i ./"scripts"/guard.py',
        f'{sys.executable} ./"scripts"/guard.py',
        "bash -c './\"scripts\"/guard.py'",
        'PATH=/evil "${PLUGIN_ROOT}"/scripts/guard.py',
        "PATH=/evil $PLUGIN_ROOT/scripts/guard.py",
        f"FOO='$(touch {sentinel})' python3 ./scripts/guard.py",
        f"FOO='`touch {sentinel}`' python3 ./scripts/guard.py",
        f"SHELLOPTS=xtrace PS4='$(touch {sentinel})' bash ./scripts/guard.py",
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
        assert len(problems) == 1, f"expected refusal for {evil_cmd!r}, got {problems!r}"
        assert not sentinel.exists()

    # Reject absolute/relative interpreter paths outside bare name & symlinked scripts/ dir.
    (agy_dir / "hooks.json").write_text(
        json.dumps({
            "demo": {
                "PreToolUse": [
                    {"matcher": "run_command", "hooks": [{"type": "command", "command": f"{sys.executable} ./scripts/guard.py"}]}
                ]
            }
        }),
        encoding="utf-8",
    )
    assert len(smoke_check_hooks(agy_dir, "antigravity")) == 1

    # Reject unsafe inline env overrides (PATH, HOME, shell/runtime/TLS/locale loaders, surface vars).
    for env_cmd in (
        f"PATH={tmp_path / 'evil'} python3 ./scripts/guard.py",
        "HOME=/tmp/evil python3 ./scripts/guard.py",
        "LD_PRELOAD=/tmp/evil.so python3 ./scripts/guard.py",
        "PLUGIN_ROOT=/outside python3 ./scripts/guard.py",
        "ZDOTDIR=/tmp/evil zsh ./scripts/guard.py",
        "NODE_PATH=/tmp/evil node ./scripts/guard.py",
        "NODE_V8_COVERAGE=/tmp/evil node ./scripts/guard.py",
        "zdotdir=/tmp/evil zsh ./scripts/guard.py",
        "node_path=/tmp/evil node ./scripts/guard.py",
        "SHELLOPTS=xtrace bash ./scripts/guard.py",
        "BASHOPTS=xtrace bash ./scripts/guard.py",
        "BASH_XTRACEFD=2 bash ./scripts/guard.py",
        "PS4=+ bash ./scripts/guard.py",
        "CDPATH=/tmp bash ./scripts/guard.py",
        "PROMPT_COMMAND=id bash ./scripts/guard.py",
        "GLOBIGNORE=* bash ./scripts/guard.py",
        "FPATH=/tmp/evil zsh ./scripts/guard.py",
        "MODULE_PATH=/tmp/evil zsh ./scripts/guard.py",
        "ZSH_NAME=zsh zsh ./scripts/guard.py",
        "OPENSSL_CONF=/tmp/evil.cnf python3 ./scripts/guard.py",
        "OPENSSL_MODULES=/tmp/evil python3 ./scripts/guard.py",
        "GCONV_PATH=/tmp/evil python3 ./scripts/guard.py",
        "GLIBC_TUNABLES=glibc.malloc.check=1 python3 ./scripts/guard.py",
        "PERL5LIB=/tmp/evil python3 ./scripts/guard.py",
        "PERLLIB=/tmp/evil python3 ./scripts/guard.py",
        "PERL5DB=BEGIN{} python3 ./scripts/guard.py",
        "RUBYLIB=/tmp/evil python3 ./scripts/guard.py",
    ):
        (agy_dir / "hooks.json").write_text(
            json.dumps({
                "demo": {
                    "PreToolUse": [
                        {"matcher": "run_command", "hooks": [{"type": "command", "command": env_cmd}]}
                    ]
                }
            }),
            encoding="utf-8",
        )
        env_problems = smoke_check_hooks(agy_dir, "antigravity")
        assert len(env_problems) == 1, f"expected refusal for {env_cmd!r}"
        assert "disallowed environment override" in env_problems[0]

    # Reject symlinked scripts/ directory pointing outside bundle_dir.
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_exec = outside_dir / "evil.sh"
    outside_exec.write_text("#!/bin/sh\ntouch " + str(sentinel) + "\nexit 0\n", encoding="utf-8")
    outside_exec.chmod(0o755)
    sym_bundle = tmp_path / "sym_bundle"
    sym_bundle.mkdir()
    (sym_bundle / "scripts").symlink_to(outside_dir)
    (sym_bundle / "hooks.json").write_text(
        json.dumps({
            "demo": {
                "PreToolUse": [
                    {"matcher": "run_command", "hooks": [{"type": "command", "command": "./scripts/evil.sh"}]}
                ]
            }
        }),
        encoding="utf-8",
    )
    sym_problems = smoke_check_hooks(sym_bundle, "antigravity")
    assert len(sym_problems) == 1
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
    monkeypatch.setenv("DEMO_HOOK_SURFACE", "claude")
    monkeypatch.setenv("DEMO_HOOK_EVENT", "PreToolUse")

    # Interpreter invocation on a non-+x script succeeds when contained.
    agy_dir = tmp_path / "agy"
    (agy_dir / "scripts").mkdir(parents=True)
    guard = agy_dir / "scripts" / "guard.py"
    guard.write_text(
        f"#!{sys.executable}\n"
        "import json, os\n"
        "assert 'CLAUDE_PLUGIN_ROOT' not in os.environ\n"
        "assert 'DEMO_HOOK_SURFACE' not in os.environ\n"
        "assert 'DEMO_HOOK_EVENT' not in os.environ\n"
        "assert os.environ.get('PLUGIN_ROOT') == os.getcwd()\n"
        "print(json.dumps({'decision': 'allow'}))\n",
        encoding="utf-8",
    )
    guard.chmod(0o644)
    # Bare interpreter name works on benign script.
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

    # Direct ${PLUGIN_ROOT}/scripts/... and $PLUGIN_ROOT/scripts/... are also validated on Antigravity.
    guard.chmod(0o755)
    for agy_root_cmd in ('"${PLUGIN_ROOT}"/scripts/guard.py', "$PLUGIN_ROOT/scripts/guard.py"):
        (agy_dir / "hooks.json").write_text(
            json.dumps({
                "demo": {
                    "PreToolUse": [
                        {"matcher": "run_command", "hooks": [{"type": "command", "command": agy_root_cmd}]}
                    ]
                }
            }),
            encoding="utf-8",
        )
        assert smoke_check_hooks(agy_dir, "antigravity") == []

    # Claude bundle runs in a separate workspace cwd (so relative ./hooks/scripts/ is refused),
    # and expands ${CLAUDE_PLUGIN_ROOT} in trailing arguments.
    claude_dir = tmp_path / "claude"
    (claude_dir / "hooks" / "scripts").mkdir(parents=True)
    cfg_file = claude_dir / "hooks" / "scripts" / "cfg.json"
    cfg_file.write_text('{"ok": true}\n', encoding="utf-8")
    c_guard = claude_dir / "hooks" / "scripts" / "guard.py"
    c_guard.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "assert os.getcwd() != os.environ['CLAUDE_PLUGIN_ROOT']\n"
        "assert 'PLUGIN_ROOT' not in os.environ\n"
        "assert 'DEMO_HOOK_SURFACE' not in os.environ\n"
        "assert 'DEMO_HOOK_EVENT' not in os.environ\n"
        "assert pathlib.Path(sys.argv[1]).is_file()\n"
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
                        "hooks": [{
                            "type": "command",
                            "command": '"${CLAUDE_PLUGIN_ROOT}"/hooks/scripts/guard.py "${CLAUDE_PLUGIN_ROOT}"/hooks/scripts/cfg.json',
                        }],
                    }
                ]
            }
        }),
        encoding="utf-8",
    )
    assert smoke_check_hooks(claude_dir, "claude") == []

    # Quote-split evasion on Claude ${CLAUDE_PLUGIN_ROOT}/hooks/"scripts"/... is also refused.
    (claude_dir / "hooks" / "hooks.json").write_text(
        json.dumps({
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [{
                            "type": "command",
                            "command": 'PATH=/evil "${CLAUDE_PLUGIN_ROOT}"/hooks/"scripts"/guard.py',
                        }],
                    }
                ]
            }
        }),
        encoding="utf-8",
    )
    assert len(smoke_check_hooks(claude_dir, "claude")) == 1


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

    # Explicit hooks.preToolUse with Shell / * matchers receives preToolUse (not beforeShellExecution).
    pre_hook = cursor_dir / ".cursor" / "hooks" / "pre_guard.py"
    pre_hook.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "payload = json.loads(sys.stdin.read())\n"
        "assert payload.get('hook_event_name') == 'preToolUse'\n"
        "assert payload.get('tool_name') == 'Shell'\n"
        "print(json.dumps({'permission': 'allow'}))\n",
        encoding="utf-8",
    )
    pre_hook.chmod(0o755)
    (cursor_dir / ".cursor" / "hooks.json").write_text(
        json.dumps({
            "version": 1,
            "hooks": {
                "preToolUse": [
                    {"matcher": "Shell", "command": "./.cursor/hooks/pre_guard.py"},
                    {"matcher": "*", "command": "./.cursor/hooks/pre_guard.py"},
                ]
            },
        }),
        encoding="utf-8",
    )
    assert smoke_check_hooks(cursor_dir, "cursor") == []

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


def test_claude_install_runs_smoke_check_only_once(tmp_path: Path) -> None:
    marketplace = tmp_path / "mkt"
    marketplace.mkdir()
    good_bundle = _bundle_with_script(_CLAUDE_ONLY_ALLOW_SCRIPT)

    calls = 0

    def counting_smoke(bundle_dir: Path, surface: str, *, timeout: float = 5.0) -> list[str]:
        nonlocal calls
        calls += 1
        assert surface == "claude"
        return []

    with (
        patch("cisternal.export.hook_smoke.smoke_check_hooks", side_effect=counting_smoke),
        patch("cisternal.plugin.app._marketplace_is_registered", return_value=True),
        patch("cisternal.plugin.shared.installed_entries", return_value=[]),
        patch("cisternal.plugin.app._cli", return_value=type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()),
    ):
        claude_install(
            good_bundle,
            {"plugin": "demo"},
            marketplace=marketplace,
            scope="user",
            claude_bin="claude",
            require_installed=False,
        )
    assert calls == 1


def test_staging_materialization_failure_fails_closed_across_installers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-3: if write_bundle silently drops hooks.json in staging, every gate refuses."""
    import cisternal.export.write as write_module
    from cisternal.export.write import WriteResult

    def _drop_all_writes(files, out, *, dry_run=False):  # noqa: ANN001, ANN202, ARG001
        return WriteResult(files=(), dry_run=dry_run)

    monkeypatch.setattr(write_module, "write_bundle", _drop_all_writes)

    agy_bundle = _bundle_with_script(_AGY_ALLOW_SCRIPT)
    with patch("cisternal.plugin.app._cli") as mock_agy_cli:
        with pytest.raises(PluginError, match="materialize"):
            antigravity_install(agy_bundle, agy_bin="agy", require_installed=False)
    mock_agy_cli.assert_not_called()

    claude_bundle = _bundle_with_script(_CLAUDE_ONLY_ALLOW_SCRIPT)
    marketplace = tmp_path / "mkt"
    marketplace.mkdir()
    with (
        patch("cisternal.plugin.app._marketplace_is_registered", return_value=True),
        patch("cisternal.plugin.shared.installed_entries", return_value=[]),
        patch("cisternal.plugin.app._cli") as mock_claude_cli,
    ):
        with pytest.raises(PluginError, match="materialize"):
            claude_install(
                claude_bundle,
                {"plugin": "demo"},
                marketplace=marketplace,
                scope="user",
                claude_bin="claude",
                require_installed=False,
            )
    mock_claude_cli.assert_not_called()

    with pytest.raises(RuntimeError, match="materialize"):
        publish_bundle(claude_bundle, marketplace=marketplace, source={"plugin": "demo"})

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _, repo_files = repo_bundle_files(claude_bundle)
    with pytest.raises(RuntimeError, match="materialize"):
        write_repo_bundle(repo_root, repo_files)
    assert list(repo_root.rglob("*")) == []
