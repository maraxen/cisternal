"""Ways an agent's limit could still be lost in silence (review of debt 4796).

Agents are files on disk loaded through a manifest, because that is where the
losses happened: a value replaced, a key given twice, a file left behind.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

from cisternal.assets.bundle import AgentAsset, AssetBundle, BundleMetadata
from cisternal.assets.manifest import ManifestAssetSource
from cisternal.assets.snapshot import dumps_snapshot, loads_snapshot
from cisternal.export.antigravity import antigravity_agent_skips
from cisternal.export.claude import ClaudeEmitter
from cisternal.export.copilot import CopilotEmitter
from cisternal.export.notes import export_notes

HEAD = "---\nname: fx-agent\ndescription: d\n"
END = "---\nBody\n"
MARKET = '\n[plugin.marketplace]\nname = "fx-market"\n'


def _repo(root: Path, text: str, entry: str = "") -> Path:
    (root / ".praxia").mkdir(parents=True)
    (root / "agents").mkdir()
    (root / "agents" / "fx-agent.md").write_bytes(text.encode("utf-8"))
    manifest = root / ".praxia" / "manifest.toml"
    manifest.write_text(
        '[plugin]\nname = "fx-plugin"\nversion = "1.0.0"\ndescription = "d"\n\n'
        '[[plugin.agents]]\nname = "fx-agent"\npath = "agents/fx-agent.md"\n'
        f'description = "Fixture agent"\n{entry}\n{MARKET}',
        encoding="utf-8",
    )
    return manifest


def _load(root: Path, text: str, entry: str = "") -> AssetBundle:
    return ManifestAssetSource(_repo(root, text, entry)).load().bundle


def _claude(bundle: AssetBundle) -> str | None:
    return ClaudeEmitter().emit(bundle).get("agents/fx-agent.md")


# --- a manifest value that allows more than the file --------------------------


@pytest.mark.parametrize(
    ("file_lines", "entry", "named"),
    [
        ("tools: [Read]\n", 'tools = ["Read", "Bash"]', "the file's tools (Read)"),
        ("default_tools: [Read]\n", 'tools = ["Bash"]', "the file's tools (Read)"),
        ("tools: [Read]\n", 'default_tools = ["Bash"]', "the file's tools (Read)"),
        ("tools: []\n", 'tools = ["Read"]', "the file's tools (none)"),
        ("disallowedTools: [Bash, Write]\n", 'disallowedTools = ["Bash"]', "disallowedTools (Bash, Write)"),
    ],
)
def test_a_wider_manifest_value_wins_but_is_named(
    tmp_path: Path, file_lines: str, entry: str, named: str
) -> None:
    bundle = _load(tmp_path, HEAD + file_lines + END, entry)

    assert _claude(bundle) is not None
    assert [n for n in export_notes("claude", bundle) if named in n]


def test_a_narrower_manifest_value_needs_no_line(tmp_path: Path) -> None:
    bundle = _load(tmp_path, HEAD + "tools: [Read, Bash]\n" + END, 'tools = ["Read"]')

    assert export_notes("claude", bundle) == []


def test_manifest_tools_and_default_tools_that_disagree_leave_it_out(tmp_path: Path) -> None:
    bundle = _load(tmp_path, HEAD + END, 'tools = ["Read", "Bash"]\ndefault_tools = ["Read"]')

    assert _claude(bundle) is None
    assert "disagrees with tools" in "".join(export_notes("claude", bundle))


# --- settings the loader must not skip ----------------------------------------


@pytest.mark.parametrize(
    ("lines", "entry"),
    [
        ("tools: [Read]\ntools: [Read, Bash]\n", ""),
        ("disallowedTools: [Bash]\ndisallowedTools: []\n", ""),
        ("permissionMode: plan\npermissionMode: default\n", ""),
        ("x: &x\n  disallowedTools: [Bash]\n<<: *x\n", ""),
        ("tools: [Read, '']\n", ""),
        ("", 'disallowed_tools = ["Bash"]'),
        ("", "permissionMode = 3"),
        ("", 'permissionMode = "plan"'),
    ],
)
def test_an_unclear_limit_leaves_the_agent_out(tmp_path: Path, lines: str, entry: str) -> None:
    bundle = _load(tmp_path, HEAD + lines + END, entry)

    assert _claude(bundle) is None
    assert "left out agent fx-agent" in "".join(export_notes("claude", bundle))


def test_an_unknown_manifest_key_is_named(tmp_path: Path) -> None:
    bundle = _load(tmp_path, HEAD + END, "something_new = 1")

    assert _claude(bundle) is not None
    assert "something_new" in "".join(export_notes("claude", bundle))


def test_an_empty_manifest_default_tools_is_ignored_and_named(tmp_path: Path) -> None:
    bundle = _load(tmp_path, HEAD + END, "default_tools = []")

    assert _claude(bundle) is not None
    assert "default_tools = []" in "".join(export_notes("claude", bundle))


def test_no_tools_survives_a_snapshot_and_yields_to_manifest_tools(tmp_path: Path) -> None:
    empty = loads_snapshot(dumps_snapshot(_load(tmp_path / "a", HEAD + "tools: []\n" + END)))
    given = _load(tmp_path / "b", HEAD + "tools: []\n" + END, 'tools = ["Read"]')

    assert "tools: []" in CopilotEmitter().emit(empty)["agents/fx-agent.agent.md"]
    assert given.agents[0].no_tools is False


# --- frontmatter that cannot be read ------------------------------------------

UNREADABLE = {
    "unquoted colon": "---\nname: fx-agent\ndescription: Use when: reviewing code\n{}---\nBody\n",
    "tab": "---\nname: fx-agent\nmeta:\n\tx: 1\n{}---\nBody\n",
    "byte-order mark": "\ufeff---\nname: fx-agent\n{}---\nBody\n",
    "blank line first": "\n---\nname: fx-agent\n{}---\nBody\n",
    "windows line ends": "\n---\r\nname: fx-agent\r\n{}---\r\nBody\r\n",
}


@pytest.mark.parametrize("case", UNREADABLE)
def test_unreadable_frontmatter_with_no_limit_is_written_as_before(tmp_path: Path, case: str) -> None:
    # The body mentions tools: only the block itself counts.
    bundle = _load(tmp_path, UNREADABLE[case].format("") + "Explain the tools.\n")

    assert _claude(bundle) is not None
    assert "could not be read" in "".join(export_notes("claude", bundle))
    assert [name for name, _ in antigravity_agent_skips(bundle)] == ["fx-agent"]


@pytest.mark.parametrize("line", ["tools: Read\n", "disallowed-tools: Bash\n", "permissionMode: plan\n", '"\\x74ools": Read\n'])
@pytest.mark.parametrize("case", UNREADABLE)
def test_unreadable_frontmatter_that_may_hold_a_limit_is_left_out(
    tmp_path: Path, case: str, line: str
) -> None:
    bundle = _load(tmp_path, UNREADABLE[case].format(line))

    assert _claude(bundle) is None


@pytest.mark.parametrize(
    "block",
    [
        "description: Use when: fixing build tools\n",
        'description: Use it. Examples:\\n\\n<example>\\nuser: "hi"\\n</example>\n',
        "description: The tools are listed below\nmeta: a: b\n",
    ],
)
def test_prose_about_tools_or_a_backslash_is_not_a_limit(tmp_path: Path, block: str) -> None:
    bundle = _load(tmp_path, "---\nname: fx-agent\n" + block + END)

    assert "could not be read" in "".join(export_notes("claude", bundle))
    assert _claude(bundle) is not None


@pytest.mark.parametrize(
    "line",
    [
        "? tools\n: Read\n", "{a: 1, tools: Read}\n", "'tools' : Read\n", "k: &t tools\n*t : Read\n",
        "- ? tools\n  : Read\n",
    ],
)
def test_a_limit_in_another_yaml_form_is_still_seen_when_unreadable(tmp_path: Path, line: str) -> None:
    bundle = _load(tmp_path, "---\ndescription: Use when: x\n" + line + END)

    assert _claude(bundle) is None


def test_a_long_dash_line_does_not_hide_a_limit(tmp_path: Path) -> None:
    assert _claude(_load(tmp_path, "------\ntools: [Read]\n" + END)) is None


def test_a_key_that_is_not_text_is_named_and_the_agent_kept(tmp_path: Path) -> None:
    bundle = _load(tmp_path, HEAD + "2024: x\non: push\n" + END)

    assert _claude(bundle) is not None
    assert "2024" in "".join(export_notes("claude", bundle))


# --- files and copies around the export ----------------------------------------


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from cisternal.registration.registry import clear_registry

    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.chdir(tmp_path)
    clear_registry()
    return home


def _run(app, args: list[str]) -> int:  # type: ignore[no-untyped-def]
    try:
        app(args)
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def _plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    from cisternal.plugin import PluginSpec, plugin_app

    (tmp_path / "site" / "fx_review").mkdir(parents=True)
    (tmp_path / "site" / "fx_review" / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path / "site"))
    importlib.invalidate_caches()
    return plugin_app(PluginSpec(name="fx-plugin", package="fx_review", version="1.0.0", cli="fx"))


PLAN = HEAD + "permissionMode: plan\n" + END


def test_repo_bundle_and_its_check_name_a_left_out_agent(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _repo(tmp_path / "repo", PLAN)
    plugin = _plugin(tmp_path, monkeypatch)

    for extra in ([], ["--check"]):
        assert _run(plugin, ["repo-bundle", "--manifest", str(manifest), *extra]) == 0
        assert capsys.readouterr().out.count("left out agent fx-agent") == 1


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("surface", "path"),
    [
        ("claude", "agents/fx-agent.md"),
        ("antigravity", "agents/fx-agent.md"),
        ("cursor", "agents/fx-agent.agent.md"),
        ("copilot", "agents/fx-agent.agent.md"),
        ("opencode", ".opencode/agents/fx-agent.md"),
    ],
)
def test_exports_name_an_older_file_of_a_left_out_agent(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], surface: str, path: str, dry_run: bool,
) -> None:
    from cisternal.cli import app

    manifest = _repo(tmp_path / "repo", PLAN)
    old = tmp_path / "out" / path
    old.parent.mkdir(parents=True)
    old.write_text("old", encoding="utf-8")
    tail = ["--manifest", str(manifest), "--out", str(tmp_path / "out"), *(["--dry-run"] if dry_run else [])]

    assert _run(app, ["assets", "export", "--surface", surface, *tail]) == 0
    assert f"still there: {old}" in capsys.readouterr().out
    assert _run(_plugin(tmp_path, monkeypatch), ["export", surface, *tail]) == 0
    assert f"still there: {old}" in capsys.readouterr().out
    assert old.read_text(encoding="utf-8") == "old"


@pytest.mark.parametrize("surface", ["claude", "antigravity"])
def test_only_a_limited_agents_file_is_a_leftover(tmp_path: Path, surface: str) -> None:
    from cisternal.export.notes import leftover_agent_files

    agents = (
        AgentAsset(name="stub", description="d", body=""),
        AgentAsset(name="bare", description="", body=""),
        AgentAsset(name="limited", description="d", body="b", permission_mode="plan"),
        AgentAsset(name="limited-stub", description="d", body="", permission_mode="plan"),
    )
    (tmp_path / "agents").mkdir()
    for agent in agents:
        (tmp_path / "agents" / f"{agent.name}.md").write_text("x", encoding="utf-8")
    bundle = AssetBundle(metadata=BundleMetadata(name="fx-plugin", version="1.0.0"), agents=agents)

    found = [p.stem for p in leftover_agent_files(surface, bundle, {}, tmp_path)]

    assert found == ["limited", "limited-stub"]


@pytest.mark.parametrize("dry_run", [True, False])
def test_assets_install_refuses_while_an_older_file_remains(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str], dry_run: bool
) -> None:
    from cisternal.cli import app

    manifest = _repo(tmp_path / "repo", PLAN)
    old = tmp_path / "out" / "agents" / "fx-agent.md"
    old.parent.mkdir(parents=True)
    old.write_text("old", encoding="utf-8")
    log = tmp_path / "calls"
    claude = tmp_path / "fake_claude"
    claude.write_text(f"#!{sys.executable}\nopen({str(log)!r}, 'a').write('x')\n", encoding="utf-8")
    claude.chmod(0o755)

    code = _run(app, [
        "assets", "install", "--manifest", str(manifest), "--out", str(tmp_path / "out"),
        "--claude-bin", str(claude), *(["--dry-run"] if dry_run else []),
    ])

    assert code == 1
    assert f"still there: {old}" in capsys.readouterr().out
    assert old.read_text(encoding="utf-8") == "old"
    assert not log.exists()


def test_a_left_out_agent_does_not_make_the_users_copy_a_duplicate(tmp_path: Path, home: Path) -> None:
    from cisternal.plugin.shared import find_shadowed, publish_bundle

    agents = (
        AgentAsset(name="kept", description="d", body="b"),
        AgentAsset(name="limited", description="d", body="b", permission_mode="plan"),
    )
    (home / ".claude" / "agents").mkdir()
    for name in ("kept", "limited"):
        (home / ".claude" / "agents" / f"fx-plugin-{name}.md").write_text("mine", encoding="utf-8")
    bundle = AssetBundle(metadata=BundleMetadata(name="fx-plugin", version="1.0.0"), agents=agents)
    (tmp_path / "market" / ".claude-plugin").mkdir(parents=True)
    (tmp_path / "market" / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": "fx-market", "plugins": []}), encoding="utf-8"
    )

    result = publish_bundle(bundle, marketplace=tmp_path / "market", source={})

    assert [p.name for p in find_shadowed(result, home / ".claude")] == ["fx-plugin-kept.md"]
