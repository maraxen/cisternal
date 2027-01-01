"""Agents whose limits cannot be carried are left out, and every command says so.

The agents are real files loaded through a manifest, because a limit that the
loader loses looks exactly like an agent with no limit (debt 2954).
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from cisternal.assets.bundle import (
    AgentAsset,
    AssetBundle,
    BundleMetadata,
    CommandAsset,
    HookSpecAsset,
    McpAsset,
    SkillAsset,
)
from cisternal.assets.manifest import ManifestAssetSource
from cisternal.assets.snapshot import dumps_snapshot, loads_snapshot
from cisternal.export.antigravity import (
    AntigravityEmitter,
    antigravity_agent_skips,
    antigravity_env_notes,
)
from cisternal.export.jcode import JCodeEmitter, jcode_skips
from cisternal.export.write import write_bundle
from cisternal.plugin.shared import antigravity_clashes

HEAD = "---\nname: fx-agent\ndescription: d\n"


def _repo(tmp_path: Path, agent_text: str, entry: str = "", *, encoding: str = "utf-8") -> Path:
    """A plugin repo with one agent, one MCP server and one command; returns the manifest."""
    (tmp_path / ".praxia").mkdir(parents=True)
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "fx-agent.md").write_text(agent_text, encoding=encoding)
    manifest = tmp_path / ".praxia" / "manifest.toml"
    manifest.write_text(
        '[plugin]\nname = "fx-plugin"\nversion = "1.0.0"\ndescription = "d"\n\n'
        '[plugin.mcp]\ncommand = ["fx-server"]\n\n'
        '[[plugin.agents]]\nname = "fx-agent"\npath = "agents/fx-agent.md"\n'
        f'description = "Fixture agent"\n{entry}\n',
        encoding="utf-8",
    )
    return manifest


def _load(manifest: Path) -> AssetBundle:
    return ManifestAssetSource(manifest).load().bundle


LIMITED = {
    "tools as a string": (HEAD + "tools: Read, Grep\n---\nBody\n", ""),
    "tools as a list": (HEAD + "tools:\n  - Read\n---\nBody\n", ""),
    "disallowedTools": (HEAD + "disallowedTools: Bash\n---\nBody\n", ""),
    "permissionMode": (HEAD + "permissionMode: plan\n---\nBody\n", ""),
    "allowed-tools": (HEAD + "allowed-tools: Read\n---\nBody\n", ""),
    "unknown key": (HEAD + "somethingNew: 1\n---\nBody\n", ""),
    "default_tools list": (HEAD + "default_tools: [read]\n---\nBody\n", ""),
    "default_tools empty": (HEAD + "default_tools: []\n---\nBody\n", ""),
    "default_tools multi-line": (HEAD + "default_tools: [\n  read,\n  grep]\n---\nBody\n", ""),
    "default_tools next line": (HEAD + "default_tools:\n  [read]\n---\nBody\n", ""),
    "default_tools quoted key": (HEAD + '"default_tools": [read]\n---\nBody\n', ""),
    "blank line before the block": ("\n" + HEAD + "tools: Read\n---\nBody\n", ""),
    "byte-order mark": ("\ufeff" + HEAD + "tools: Read\n---\nBody\n", ""),
    "block never closed": (HEAD + "tools: Read\n", ""),
    "invalid YAML": (HEAD + "tools: [Read\n---\nBody\n", ""),
    "odd tag": (HEAD + "x: !!bool foo\n---\nBody\n", ""),
    "odd tag on a harmless key": (HEAD + "color: !!timestamp foo\n---\nBody\n", ""),
    "zero-width space before the block": ("\u200b" + HEAD + "tools: Read\n---\nBody\n", ""),
    "no-break space before the block": ("\u00a0" + HEAD + "tools: Read\n---\nBody\n", ""),
    "not a mapping": ("---\n- tools\n---\nBody\n", ""),
    "manifest tools as a string": (HEAD + "---\nBody\n", 'tools = "Read"'),
    "manifest tools empty": (HEAD + "---\nBody\n", "tools = []"),
    "manifest tools list": (HEAD + "---\nBody\n", 'tools = ["Read"]'),
    "manifest unknown key": (HEAD + "---\nBody\n", 'disallowed_tools = ["Bash"]'),
}


@pytest.mark.parametrize("case", LIMITED)
def test_a_limited_agent_is_left_out_and_named(tmp_path: Path, case: str) -> None:
    bundle = _load(_repo(tmp_path, *LIMITED[case]))

    for source in (bundle, loads_snapshot(dumps_snapshot(bundle))):
        assert not [p for p in AntigravityEmitter().emit(source) if p.startswith("agents/")]
        assert [name for name, _ in antigravity_agent_skips(source)] == ["fx-agent"]


@pytest.mark.parametrize(
    "text",
    [
        HEAD + "model: haiku\ncolor: blue\n---\nBody\n",
        "Body with no frontmatter\n",
        "---\n---\nBody\n",
    ],
)
def test_an_agent_with_no_limit_is_exported(tmp_path: Path, text: str) -> None:
    bundle = _load(_repo(tmp_path, text))

    for source in (bundle, loads_snapshot(dumps_snapshot(bundle))):
        assert "agents/fx-agent.md" in AntigravityEmitter().emit(source)
        assert antigravity_agent_skips(source) == []


def test_an_older_snapshot_does_not_read_as_unlimited(tmp_path: Path) -> None:
    doc = json.loads(dumps_snapshot(_load(_repo(tmp_path, HEAD + "---\nBody\n"))))
    for agent in doc["bundle"]["agents"]:
        del agent["unread_limits"]  # as written before the field existed

    [(name, reason)] = antigravity_agent_skips(loads_snapshot(json.dumps(doc)))

    assert name == "fx-agent"
    assert "assets snapshot" in reason


def test_a_snapshot_agent_with_tools_keeps_its_old_form() -> None:
    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1"),
        agents=(AgentAsset(name="a", tools=("read",), body="b"),),
    )

    assert "unread_limits" not in dumps_snapshot(bundle)
    assert loads_snapshot(dumps_snapshot(bundle)) == bundle


@pytest.mark.skipif(shutil.which("agy") is None, reason="agy is not installed")
def test_agy_loads_an_agent_with_an_emoji_description(tmp_path: Path) -> None:
    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0", description="d"),
        agents=(AgentAsset(name="a", description="Checks: things \U0001f600 # now", body="b"),),
    )
    write_bundle(AntigravityEmitter().emit(bundle), tmp_path / "plugin")
    (tmp_path / "home").mkdir()

    result = subprocess.run(  # noqa: S603
        ["agy", "plugin", "validate", "--json", str(tmp_path / "plugin")],  # noqa: S607
        env={"HOME": str(tmp_path / "home"), "PATH": os.environ["PATH"], "TERM": "dumb"},
        capture_output=True, text=True, timeout=60, check=False,
    )

    report = json.loads(result.stdout)
    assert [f for f in report["findings"] if f["severity"] == "error"] == []
    assert report["components"]["agents"] == 1


def test_a_placeholder_default_is_never_printed() -> None:
    srv = McpAsset(name="s", command=("x",), env=(("KEY", "${OTHER:-hunter2}"),))
    bundle = AssetBundle(metadata=BundleMetadata(name="p", version="1"), mcp_servers=(srv,))

    [note] = antigravity_env_notes(bundle)

    assert "OTHER" in note
    assert "hunter2" not in note


def test_an_unclosed_placeholder_is_plain_text_and_not_printed() -> None:
    srv = McpAsset(name="s", command=("x",), env=(("KEY", "pa${hunter2"),))
    bundle = AssetBundle(metadata=BundleMetadata(name="p", version="1"), mcp_servers=(srv,))

    assert antigravity_env_notes(bundle) == []


@pytest.mark.parametrize("char", [chr(0x7F), chr(0xFFFE)])
def test_an_agent_yaml_cannot_hold_is_named_not_lost(char: str) -> None:
    agent = AgentAsset(name="a", description=f"d{char}", body="b")
    bundle = AssetBundle(metadata=BundleMetadata(name="p", version="1"), agents=(agent,))

    assert [name for name, _ in antigravity_agent_skips(bundle)] == ["a"]
    assert "agents/a.md" not in AntigravityEmitter().emit(bundle)


def test_jcode_names_everything_it_leaves_out() -> None:
    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1"),
        commands=(CommandAsset(name="fx-command"),),
        hook_specs=(HookSpecAsset(event="PreToolUse", matcher="*", script="fx-hook.sh"),),
        mcp_servers=(McpAsset(name="fx-url", command=("https://example.com/mcp",)),),
    )

    lines = "\n".join(jcode_skips(bundle))

    assert JCodeEmitter().emit(bundle) == {}
    for name in ("fx-command", "fx-hook.sh", "fx-url"):
        assert name in lines


# --- what the commands print ------------------------------------------------


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from cisternal.registration.registry import clear_registry

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.chdir(tmp_path)
    clear_registry()
    return home


def _run(app, args: list[str]) -> int:
    try:
        app(args)
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def _plugin_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from cisternal.plugin import PluginSpec, plugin_app

    (tmp_path / "site" / "fx_left_out").mkdir(parents=True)
    (tmp_path / "site" / "fx_left_out" / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path / "site"))
    importlib.invalidate_caches()
    return plugin_app(PluginSpec(name="fx-plugin", package="fx_left_out", version="1.0.0", cli="fx"))


def _fake_agy(tmp_path: Path) -> tuple[Path, Path]:
    log = tmp_path / "agy_calls"
    script = tmp_path / "fake_agy"
    script.write_text(
        f"#!{sys.executable}\nimport sys\nopen({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, log


EXPECTED = {
    "antigravity": "left out agent fx-agent",
    "jcode": "left out agent fx-agent",
    "pi": "pi install does not load MCP servers",
}


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("surface", EXPECTED)
def test_both_export_commands_print_what_is_left_out(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], surface: str, dry_run: bool,
) -> None:
    from cisternal.cli import app

    manifest = _repo(tmp_path / "repo", HEAD + "tools: Read\n---\nBody\n")
    tail = ["--manifest", str(manifest), *(["--dry-run"] if dry_run else [])]

    assert _run(app, ["assets", "export", "--surface", surface, "--out", str(tmp_path / "a"), *tail]) == 0
    assert EXPECTED[surface] in capsys.readouterr().out

    plugin = _plugin_app(tmp_path, monkeypatch)
    assert _run(plugin, ["export", surface, "--out", str(tmp_path / "b"), *tail]) == 0
    assert EXPECTED[surface] in capsys.readouterr().out


@pytest.mark.parametrize("dry_run", [True, False])
def test_install_prints_what_is_left_out(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], dry_run: bool,
) -> None:
    manifest = _repo(tmp_path / "repo", HEAD + "tools: Read\n---\nBody\n")
    agy, _log = _fake_agy(tmp_path)
    args = ["install", "antigravity", "--manifest", str(manifest), "--agy-bin", str(agy)]

    _run(_plugin_app(tmp_path, monkeypatch), [*args, *(["--dry-run"] if dry_run else [])])

    assert EXPECTED["antigravity"] in capsys.readouterr().out


@pytest.mark.parametrize("dry_run", [True, False])
def test_install_and_dry_run_refuse_the_same_duplicate(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], dry_run: bool,
) -> None:
    config = home / ".gemini" / "config" / "mcp_config.json"
    config.parent.mkdir(parents=True)
    # A manifest's server is named after its plugin.
    config.write_text('{"mcpServers": {"fx-plugin": {"command": "x"}}}', encoding="utf-8")
    manifest = _repo(tmp_path / "repo", HEAD + "---\nBody\n")
    agy, log = _fake_agy(tmp_path)
    args = ["install", "antigravity", "--manifest", str(manifest), "--agy-bin", str(agy)]
    before = sorted(home.rglob("*"))

    code = _run(_plugin_app(tmp_path, monkeypatch), [*args, *(["--dry-run"] if dry_run else [])])

    assert code == 1
    assert "refused: MCP server 'fx-plugin'" in capsys.readouterr().out
    assert sorted(home.rglob("*")) == before
    assert not log.exists() or "plugin install" not in log.read_text(encoding="utf-8")


# --- reading the Antigravity home -------------------------------------------


def _bundle() -> AssetBundle:
    return AssetBundle(
        metadata=BundleMetadata(name="fx-plugin", version="1"),
        mcp_servers=(McpAsset(name="fx-srv", command=("x",)),),
        skills=(SkillAsset(name="fx-skill", description="d", body="b"),),
        agents=(
            AgentAsset(name="fx-agent", description="d", body="b"),
            AgentAsset(name="fx-limited", description="d", body="b", tools=("read",)),
        ),
    )


@pytest.mark.parametrize("folder", ["config/skills", "antigravity-cli/skills", "skills"])
def test_user_skill_folders_are_compared(tmp_path: Path, folder: str) -> None:
    (tmp_path / folder / "fx-skill").mkdir(parents=True)

    assert [c.name for c in antigravity_clashes(_bundle(), tmp_path).other] == ["fx-skill"]


def test_user_agents_are_compared_but_not_with_agents_left_out(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    for name in ("fx-agent", "fx-limited"):
        (tmp_path / "agents" / f"{name}.md").write_text("x", encoding="utf-8")

    assert [c.name for c in antigravity_clashes(_bundle(), tmp_path).other] == ["fx-agent"]


def test_a_disabled_plugin_still_refuses_a_duplicate(tmp_path: Path) -> None:
    plugin = tmp_path / "config" / "plugins" / "other"
    plugin.mkdir(parents=True)
    (plugin / "mcp_config.json").write_text('{"mcpServers": {"fx-srv": {}}}', encoding="utf-8")
    (tmp_path / "config" / "config.json").write_text(
        '{"plugins": {"other": {"enabled": false}}}', encoding="utf-8"
    )

    assert [c.name for c in antigravity_clashes(_bundle(), tmp_path).mcp] == ["fx-srv"]


@pytest.mark.parametrize("text", ["[]", '{"mcpServers": []}', "{broken", "[" * 100_000])
def test_a_malformed_mcp_file_is_unknown(tmp_path: Path, text: str) -> None:
    path = tmp_path / "config" / "mcp_config.json"
    path.parent.mkdir()
    path.write_text(text, encoding="utf-8")

    assert antigravity_clashes(_bundle(), tmp_path).unknown == (str(path),)


def test_a_byte_order_mark_does_not_hide_a_duplicate(tmp_path: Path) -> None:
    path = tmp_path / "config" / "mcp_config.json"
    path.parent.mkdir()
    path.write_text('{"mcpServers": {"fx-srv": {}}}', encoding="utf-8-sig")

    assert [c.name for c in antigravity_clashes(_bundle(), tmp_path).mcp] == ["fx-srv"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
@pytest.mark.parametrize(
    "folder", ["agents", "skills", "config/plugins", "config/plugins/other/agents"]
)
def test_a_folder_that_cannot_be_listed_is_unknown(tmp_path: Path, folder: str) -> None:
    path = tmp_path / folder
    path.mkdir(parents=True)
    path.chmod(0)
    try:
        report = antigravity_clashes(_bundle(), tmp_path)
    finally:
        path.chmod(0o755)

    assert str(path) in report.unknown


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_an_unsearchable_config_folder_is_unknown_not_an_error(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config").chmod(0)
    try:
        report = antigravity_clashes(_bundle(), tmp_path)
    finally:
        (tmp_path / "config").chmod(0o755)

    assert str(tmp_path / "config" / "mcp_config.json") in report.unknown
