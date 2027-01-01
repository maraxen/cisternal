"""Tests for AntigravityEmitter (M13.1: real Antigravity plugin format)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cisternal.assets.manifest import ManifestAssetSource
from cisternal.export.antigravity import AntigravityEmitter

FIXTURE_MANIFEST = (
    Path(__file__).parent / "fixtures" / "manifest_minimal" / ".praxia" / "manifest.toml"
)


def test_antigravity_emit_manifest_minimal_fixture() -> None:
    """M13.1: plugin.json + skills/hooks.json only — no agents, no mcp_config."""
    report = ManifestAssetSource(FIXTURE_MANIFEST).load()
    files = AntigravityEmitter().emit(report.bundle)

    assert "plugin.json" in files
    assert "skills/demo-skill/SKILL.md" in files
    assert "hooks.json" in files

    assert "agents/recon.md" not in files
    assert not any(path.startswith("agents/") for path in files)
    assert "gemini-extension.json" not in files
    assert "hooks/hooks.json" not in files
    assert "mcp_config.json" not in files

    plugin = json.loads(files["plugin.json"])
    assert plugin == {
        "name": "fixture-plugin",
        "version": report.bundle.metadata.version,
        "description": "Minimal manifest for M3.1a tests",
    }

    hooks = json.loads(files["hooks.json"])
    assert set(hooks) == {"fixture-plugin"}
    assert "PreToolUse" in hooks["fixture-plugin"]
    assert "PostToolUse" not in hooks["fixture-plugin"]
    entry = hooks["fixture-plugin"]["PreToolUse"][0]
    assert entry["matcher"] == "run_command"  # Bash remapped
    assert entry["hooks"] == [{"type": "command", "command": "hooks/pre.sh"}]


def test_antigravity_agent_without_tool_limit_is_exported() -> None:
    """An agent with no tool limit is written as agents/<name>.md with name and description."""
    from cisternal.assets.bundle import AgentAsset, AssetBundle, BundleMetadata

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        agents=(
            AgentAsset(name="agent-x", description="Agent X", body="Agent body"),
        ),
    )

    files = AntigravityEmitter().emit(bundle)

    text = files["agents/agent-x.md"]
    assert text.startswith('---\nname: agent-x\ndescription: Agent X\n---\n')
    assert text.endswith("Agent body\n")
    assert "tools:" not in text
    assert "model:" not in text


def test_antigravity_agent_with_tool_limit_is_left_out() -> None:
    """A tool limit with no translatable name is never exported with wider access."""
    from cisternal.assets.bundle import AgentAsset, AssetBundle, BundleMetadata
    from cisternal.export.antigravity import antigravity_agent_skips

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        agents=(
            AgentAsset(name="reader", description="R", body="b", tools=("Read",)),
        ),
    )

    files = AntigravityEmitter().emit(bundle)

    assert not any(path.startswith("agents/") for path in files)
    skips = antigravity_agent_skips(bundle)
    assert [name for name, _ in skips] == ["reader"]
    assert "Read" in skips[0][1]


def test_antigravity_agent_without_body_or_description_is_left_out() -> None:
    from cisternal.assets.bundle import AgentAsset, AssetBundle, BundleMetadata
    from cisternal.export.antigravity import antigravity_agent_skips

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        agents=(
            AgentAsset(name="no-body", description="D", body=""),
            AgentAsset(name="no-desc", description="", body="b"),
        ),
    )

    files = AntigravityEmitter().emit(bundle)

    assert not any(path.startswith("agents/") for path in files)
    assert set(dict(antigravity_agent_skips(bundle))) == {"no-body", "no-desc"}


def test_antigravity_plugin_json_declares_version() -> None:
    from cisternal.assets.bundle import AssetBundle, BundleMetadata

    bundle = AssetBundle(metadata=BundleMetadata(name="p", version="2.3.4"))

    plugin = json.loads(AntigravityEmitter().emit(bundle)["plugin.json"])

    assert plugin["version"] == "2.3.4"


def test_antigravity_mcp_command_args_split() -> None:
    """M13.1: mcp_config.json splits command into a bare string + args array."""
    from cisternal.assets.bundle import AssetBundle, BundleMetadata, McpAsset

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        mcp_servers=(
            McpAsset(name="test-mcp", command=("uv", "run", "python", "server.py")),
        ),
    )

    files = AntigravityEmitter().emit(bundle)

    assert ".mcp.json" not in files
    mcp = json.loads(files["mcp_config.json"])
    server = mcp["mcpServers"]["test-mcp"]
    assert server["command"] == "uv"
    assert server["args"] == ["run", "python", "server.py"]


def test_antigravity_unsupported_hook_events_dropped() -> None:
    """M13.1: only PreToolUse/PostToolUse survive; other events are silently dropped."""
    from cisternal.assets.bundle import AssetBundle, BundleMetadata, HookSpecAsset

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        hook_specs=(
            HookSpecAsset(event="PreToolUse", matcher="Bash", script="pre.sh"),
            HookSpecAsset(event="SessionStart", matcher="*", script="session.sh"),
            HookSpecAsset(event="PreCompact", matcher="*", script="compact.sh"),
        ),
    )

    files = AntigravityEmitter().emit(bundle)
    hooks = json.loads(files["hooks.json"])

    assert set(hooks["p"]) == {"PreToolUse"}


def test_antigravity_mcp_env_passthrough() -> None:
    """M13.2: mcp_config.json carries env vars through when present."""
    from cisternal.assets.bundle import AssetBundle, BundleMetadata, McpAsset

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        mcp_servers=(
            McpAsset(
                name="test-mcp",
                command=("uv", "run", "python", "server.py"),
                env=(("FOO", "bar"), ("BAZ", "qux")),
            ),
        ),
    )

    files = AntigravityEmitter().emit(bundle)
    server = json.loads(files["mcp_config.json"])["mcpServers"]["test-mcp"]

    assert server["env"] == {"FOO": "bar", "BAZ": "qux"}


def _env_server(env: tuple[tuple[str, str], ...]) -> dict[str, object]:
    from cisternal.assets.bundle import AssetBundle, BundleMetadata, McpAsset

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        mcp_servers=(McpAsset(name="srv", command=("run",), env=env),),
    )
    return json.loads(AntigravityEmitter().emit(bundle)["mcp_config.json"])["mcpServers"]["srv"]


def test_antigravity_drops_exact_self_placeholder() -> None:
    """debt 3417: KEY = "${KEY}" would pass the literal text, so it is left out."""
    server = _env_server((("KEY", "${KEY}"), ("LIT", "value")))

    assert server["env"] == {"LIT": "value"}


def test_antigravity_keeps_renamed_or_embedded_placeholder() -> None:
    """debt 3417: a placeholder that cannot work by inheritance is kept, not dropped."""
    server = _env_server((("KEY", "${OTHER}"), ("TOKEN", "x-${TOKEN}")))

    assert server["env"] == {"KEY": "${OTHER}", "TOKEN": "x-${TOKEN}"}


def test_antigravity_env_omitted_when_every_entry_is_inherited() -> None:
    server = _env_server((("KEY", "${KEY}"),))

    assert "env" not in server


def test_antigravity_kept_placeholder_is_reported_by_name(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from cisternal.assets.bundle import AssetBundle, BundleMetadata, McpAsset
    from cisternal.plugin.app import _report_export_notes

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        mcp_servers=(
            McpAsset(name="srv", command=("run",), env=(("KEY", "${OTHER}"), ("LIT", "v"))),
        ),
    )

    _report_export_notes("antigravity", bundle)

    out = capsys.readouterr().out
    assert "srv" in out and "KEY" in out
    assert "OTHER" in out
    assert "left out" not in out


def test_report_prints_one_line_per_skipped_agent(capsys: pytest.CaptureFixture[str]) -> None:
    from cisternal.assets.bundle import AgentAsset, AssetBundle, BundleMetadata
    from cisternal.plugin.app import _report_export_notes

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        agents=(
            AgentAsset(name="reader", description="R", body="b", tools=("Read",)),
            AgentAsset(name="fine", description="F", body="b"),
        ),
    )

    _report_export_notes("antigravity", bundle)

    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("left out agent reader")
    assert "Read" in lines[0]


def test_antigravity_mcp_no_env_key_when_empty() -> None:
    """M13.2: no env key at all when the server has no env vars (unchanged from M13.1)."""
    from cisternal.assets.bundle import AssetBundle, BundleMetadata, McpAsset

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        mcp_servers=(McpAsset(name="test-mcp", command=("uv", "run", "server.py")),),
    )

    files = AntigravityEmitter().emit(bundle)
    server = json.loads(files["mcp_config.json"])["mcpServers"]["test-mcp"]

    assert "env" not in server


def test_antigravity_hook_content_bundles_script_file() -> None:
    """M13.2: a hook spec with content writes scripts/<script> and references it."""
    from cisternal.assets.bundle import AssetBundle, BundleMetadata, HookSpecAsset

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        hook_specs=(
            HookSpecAsset(
                event="PreToolUse",
                matcher="Bash",
                script="pre.sh",
                content="#!/bin/bash\necho pre\n",
            ),
        ),
    )

    files = AntigravityEmitter().emit(bundle)

    assert files["scripts/pre.sh"] == "#!/bin/bash\necho pre\n"
    hooks = json.loads(files["hooks.json"])
    entry = hooks["p"]["PreToolUse"][0]
    assert entry["hooks"] == [{"type": "command", "command": "./scripts/pre.sh"}]


def test_antigravity_hook_without_content_no_script_file() -> None:
    """M13.2: a hook spec without content emits no scripts/ file (back-compat)."""
    from cisternal.assets.bundle import AssetBundle, BundleMetadata, HookSpecAsset

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        hook_specs=(
            HookSpecAsset(event="PreToolUse", matcher="Bash", script="pre.sh"),
        ),
    )

    files = AntigravityEmitter().emit(bundle)

    assert "scripts/pre.sh" not in files
    assert not any(path.startswith("scripts/") for path in files)
    hooks = json.loads(files["hooks.json"])
    entry = hooks["p"]["PreToolUse"][0]
    assert entry["hooks"] == [{"type": "command", "command": "pre.sh"}]


def test_antigravity_hook_resource_written_beside_script() -> None:
    """#6859: a resource lands in the script's own directory under scripts/."""
    from cisternal.assets.bundle import AssetBundle, BundleMetadata, HookSpecAsset

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        hook_specs=(
            HookSpecAsset(
                event="PreToolUse",
                matcher="Bash",
                script="agent_assets/hooks/guard.sh",
                content="#!/bin/bash\n",
                resources=(("lib.sh", "helper\n"),),
            ),
            HookSpecAsset(
                event="PostToolUse",
                matcher="Bash",
                script="post.sh",
                content="#!/bin/bash\n",
                resources=(("util.sh", "util\n"),),
            ),
        ),
    )

    files = AntigravityEmitter().emit(bundle)

    assert files["scripts/agent_assets/hooks/guard.sh"] == "#!/bin/bash\n"
    assert files["scripts/agent_assets/hooks/lib.sh"] == "helper\n"
    assert files["scripts/post.sh"] == "#!/bin/bash\n"
    assert files["scripts/util.sh"] == "util\n"
    hooks = json.loads(files["hooks.json"])
    assert hooks["p"]["PreToolUse"][0]["hooks"][0]["command"] == (
        "./scripts/agent_assets/hooks/guard.sh"
    )


def test_antigravity_resource_named_like_script_does_not_overwrite_it() -> None:
    """#6859 review: a resource whose name equals the script's file keeps the script body."""
    from cisternal.assets.bundle import AssetBundle, BundleMetadata, HookSpecAsset

    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        hook_specs=(
            HookSpecAsset(
                event="PreToolUse",
                matcher="Bash",
                script="guard.sh",
                content="#!/bin/bash\necho script\n",
                resources=(("guard.sh", "echo resource\n"),),
            ),
        ),
    )

    files = AntigravityEmitter().emit(bundle)

    assert files["scripts/guard.sh"] == "#!/bin/bash\necho script\n"


def test_antigravity_parent_segment_script_writes_no_dotdot_bundle_key(tmp_path: Path) -> None:
    """#6859 review: a script with a '..' segment is not bundled, so no scripts/ key contains '..'."""
    plugin_root = tmp_path / "plugin"
    (plugin_root / ".praxia").mkdir(parents=True)
    (plugin_root / "hooks").mkdir()
    (plugin_root / "hooks" / "pre.sh").write_text("#!/bin/bash\necho pre\n", encoding="utf-8")
    manifest = plugin_root / ".praxia" / "manifest.toml"
    manifest.write_text(
        "\n".join(
            [
                "[plugin]",
                'name = "p"',
                'version = "1.0.0"',
                'description = ""',
                'requires_praxia = "0.0.0"',
                "",
                "[[plugin.hook_specs]]",
                'event = "PreToolUse"',
                'matcher = "Bash"',
                'script = "../../x.sh"',
                'path = "hooks/pre.sh"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    report = ManifestAssetSource(manifest).load()
    assert any(".." in w for w in report.warnings)

    files = AntigravityEmitter().emit(report.bundle)
    assert not any(key.startswith("scripts/") for key in files)
