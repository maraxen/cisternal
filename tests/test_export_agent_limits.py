"""An agent's declared limits are carried by each surface, or the agent is left out and named.

Debt 4796. The rule: no export gives an agent wider access than its source
declares without a printed line, and an agent with a limit its surface cannot
carry is left out. Agents that declare no limit are written as before.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cisternal.assets.bundle import AgentAsset, AssetBundle, BundleMetadata
from cisternal.assets.manifest import ManifestAssetSource
from cisternal.assets.snapshot import dumps_snapshot, loads_snapshot
from cisternal.export.antigravity import AntigravityEmitter, antigravity_agent_skips
from cisternal.export.claude import ClaudeEmitter
from cisternal.export.copilot import CopilotEmitter
from cisternal.export.cursor import CursorEmitter
from cisternal.export.notes import export_notes
from cisternal.export.opencode import OpenCodeEmitter
from cisternal.export.pi import PiEmitter

HEAD = "---\nname: fx-agent\ndescription: d\n"
BODY = "---\nBody\n"
SURFACES = ("claude", "copilot", "cursor", "opencode", "pi")


def _repo(tmp_path: Path, agent_text: str, entry: str = "") -> Path:
    (tmp_path / ".praxia").mkdir(parents=True)
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "fx-agent.md").write_text(agent_text, encoding="utf-8")
    manifest = tmp_path / ".praxia" / "manifest.toml"
    manifest.write_text(
        '[plugin]\nname = "fx-plugin"\nversion = "1.0.0"\ndescription = "d"\n\n'
        '[[plugin.agents]]\nname = "fx-agent"\npath = "agents/fx-agent.md"\n'
        f'description = "Fixture agent"\n{entry}\n',
        encoding="utf-8",
    )
    return manifest


def _load(tmp_path: Path, text: str, entry: str = "") -> AgentAsset:
    [agent] = ManifestAssetSource(_repo(tmp_path, text, entry)).load().bundle.agents
    return agent


def _bundle(*agents: AgentAsset) -> AssetBundle:
    return AssetBundle(metadata=BundleMetadata(name="fx-plugin", version="1.0.0", description="d"), agents=agents)


def _emit(surface: str, bundle: AssetBundle) -> dict[str, str]:
    emitter = {
        "claude": ClaudeEmitter,
        "copilot": CopilotEmitter,
        "cursor": CursorEmitter,
        "opencode": OpenCodeEmitter,
        "pi": PiEmitter,
    }[surface]()
    return emitter.emit(bundle)


def _agent_files(surface: str, files: dict[str, str]) -> list[str]:
    """Paths the surface writes for an agent (AGENTS.md for pi counts as one)."""
    if surface == "pi":
        return ["AGENTS.md"] if "AGENTS.md" in files else []
    return [p for p in files if "/agents/" in f"/{p}" and p.endswith(".md")]


def _front(files: dict[str, str], path: str) -> str:
    return files[path].split("---\n", 2)[1]


# --- the loader reads what the source declares -------------------------------


@pytest.mark.parametrize(
    ("text", "tools"),
    [
        (HEAD + "tools: Read, Grep\n" + BODY, ("Read", "Grep")),
        (HEAD + "tools:\n  - Read\n  - Grep\n" + BODY, ("Read", "Grep")),
        (HEAD + "tools: Bash(git log *, git diff *), Read\n" + BODY, ("Bash(git log *, git diff *)", "Read")),
        (HEAD + "tools:\n  - Bash(git log *, git diff *)\n" + BODY, ("Bash(git log *, git diff *)",)),
        (HEAD + "default_tools: [read]\n" + BODY, ("read",)),
    ],
)
def test_a_file_tools_setting_is_read(tmp_path: Path, text: str, tools: tuple[str, ...]) -> None:
    agent = _load(tmp_path, text)

    assert agent.tools == tools
    assert agent.unread_limits == ()
    assert agent.reported_settings == ()


def test_empty_tools_in_the_file_is_no_tools(tmp_path: Path) -> None:
    agent = _load(tmp_path, HEAD + "tools: []\n" + BODY)

    assert agent.no_tools is True
    assert agent.tools == ()
    assert agent.unread_limits == ()


def test_the_manifest_tools_list_wins_over_the_file(tmp_path: Path) -> None:
    agent = _load(tmp_path, HEAD + "tools: Bash\n" + BODY, 'tools = ["Read"]')

    assert agent.tools == ("Read",)


def test_an_empty_manifest_tools_list_is_ignored_and_reported(tmp_path: Path) -> None:
    agent = _load(tmp_path, HEAD + "tools: Read\n" + BODY, "tools = []")

    assert agent.tools == ("Read",)
    assert agent.unread_limits == ()
    assert len(agent.reported_settings) == 1
    assert "empty list" in agent.reported_settings[0]


def test_denied_tools_and_permission_mode_are_read(tmp_path: Path) -> None:
    agent = _load(tmp_path, HEAD + "disallowedTools: Bash, Edit\npermissionMode: plan\n" + BODY)

    assert agent.disallowed_tools == ("Bash", "Edit")
    assert agent.permission_mode == "plan"
    assert agent.unread_limits == ()


def test_denied_tools_in_the_manifest_are_read(tmp_path: Path) -> None:
    agent = _load(tmp_path, HEAD + BODY, 'disallowedTools = ["Bash"]')

    assert agent.disallowed_tools == ("Bash",)


def test_an_empty_denied_list_is_ignored_and_reported(tmp_path: Path) -> None:
    agent = _load(tmp_path, HEAD + "disallowedTools: []\n" + BODY)

    assert agent.disallowed_tools == ()
    assert agent.unread_limits == ()
    assert len(agent.reported_settings) == 1


def test_an_unknown_key_is_reported_and_not_unread(tmp_path: Path) -> None:
    agent = _load(tmp_path, HEAD + "somethingNew: 1\n" + BODY)

    assert agent.unread_limits == ()
    assert len(agent.reported_settings) == 1
    assert "somethingNew" in agent.reported_settings[0]


@pytest.mark.parametrize(
    "text",
    [
        HEAD + "disallowed-tools: Bash\n" + BODY,  # a spelling cisternal does not read
        HEAD + "tools: [Read\n" + BODY,  # invalid YAML
        HEAD + "tools: 7\n" + BODY,  # a shape that is not a tool list
        HEAD + "tools:\n" + BODY,  # null
        HEAD + "disallowedTools: {Bash: true}\n" + BODY,
        HEAD + "permissionMode: [plan]\n" + BODY,
        HEAD + "default_tools: []\n" + BODY,
        HEAD + "tools: Read\ndefault_tools: [grep]\n" + BODY,  # the two disagree
    ],
)
def test_an_unreadable_limit_is_unread(tmp_path: Path, text: str) -> None:
    agent = _load(tmp_path, text)

    assert agent.unread_limits != ()


def test_a_manifest_tools_value_of_the_wrong_shape_is_unread(tmp_path: Path) -> None:
    agent = _load(tmp_path, HEAD + BODY, "tools = 7")

    assert agent.unread_limits != ()


def test_an_agent_with_no_limit_has_no_new_settings(tmp_path: Path) -> None:
    agent = _load(tmp_path, HEAD + "model: haiku\ncolor: blue\n" + BODY)

    assert agent.tools == ()
    assert agent.no_tools is False
    assert agent.disallowed_tools == ()
    assert agent.permission_mode == ""
    assert agent.unread_limits == ()
    assert agent.reported_settings == ()


# --- each surface carries a limit or leaves the agent out -------------------


def test_claude_writes_tools_and_denied_tools() -> None:
    agent = AgentAsset(name="fx-agent", description="d", body="Body\n", tools=("Read",), disallowed_tools=("Bash",))

    files = _emit("claude", _bundle(agent))

    assert _front(files, "agents/fx-agent.md") == (
        "name: fx-agent\ndescription: d\ntools:\n  - Read\ndisallowedTools:\n  - Bash\n"
    )
    assert export_notes("claude", _bundle(agent)) == []


@pytest.mark.parametrize(
    "agent",
    [
        AgentAsset(name="fx-agent", description="d", body="Body\n", permission_mode="plan"),
        AgentAsset(name="fx-agent", description="d", body="Body\n", no_tools=True),
        AgentAsset(name="fx-agent", description="d", body="Body\n", unread_limits=("tools: [",)),
    ],
)
def test_claude_leaves_out_what_it_cannot_carry_and_names_it(agent: AgentAsset) -> None:
    bundle = _bundle(agent)

    assert _agent_files("claude", _emit("claude", bundle)) == []
    [line] = export_notes("claude", bundle)
    assert line.startswith("left out agent fx-agent (not exported to claude):")


def test_claude_keeps_an_agent_with_an_unknown_key_and_says_so() -> None:
    agent = AgentAsset(name="fx-agent", description="d", body="Body\n", reported_settings=("somethingNew is not a setting cisternal reads",))

    files = _emit("claude", _bundle(agent))

    assert "agents/fx-agent.md" in files
    [line] = export_notes("claude", _bundle(agent))
    assert "somethingNew" in line and "fx-agent" in line


@pytest.mark.parametrize(
    "agent",
    [
        AgentAsset(name="fx-agent", description="d", body="Body\n", disallowed_tools=("Bash",)),
        AgentAsset(name="fx-agent", description="d", body="Body\n", permission_mode="plan"),
        AgentAsset(name="fx-agent", description="d", body="Body\n", no_tools=True),
        AgentAsset(name="fx-agent", description="d", body="Body\n", unread_limits=("x",)),
    ],
)
def test_copilot_leaves_out_denied_tools_and_permission_modes(agent: AgentAsset) -> None:
    bundle = _bundle(agent)

    files = _emit("copilot", bundle)

    if agent.no_tools:
        assert _front(files, "agents/fx-agent.agent.md").endswith("tools: []\n")
        assert export_notes("copilot", bundle) == []
    else:
        assert "agents/fx-agent.agent.md" not in files
        assert "fx-agent" not in json.loads(files["plugin.json"]).get("agents", [])
        [line] = export_notes("copilot", bundle)
        assert "left out agent fx-agent (not exported to copilot)" in line


def test_copilot_writes_tools_and_an_empty_list_as_no_tools() -> None:
    allow = AgentAsset(name="fx-agent", description="d", body="Body\n", tools=("read", "grep"))
    none = AgentAsset(name="fx-none", description="d", body="Body\n", no_tools=True)

    files = _emit("copilot", _bundle(allow, none))

    assert "  - read\n  - grep\n" in files["agents/fx-agent.agent.md"]
    assert _front(files, "agents/fx-none.agent.md").endswith("tools: []\n")


@pytest.mark.parametrize(
    "agent",
    [
        AgentAsset(name="fx-agent", description="d", body="Body\n", disallowed_tools=("Bash",)),
        AgentAsset(name="fx-agent", description="d", body="Body\n", permission_mode="plan"),
        AgentAsset(name="fx-agent", description="d", body="Body\n", no_tools=True),
    ],
)
def test_cursor_leaves_out_what_it_cannot_confirm_and_names_it(agent: AgentAsset) -> None:
    bundle = _bundle(agent)

    files = _emit("cursor", bundle)

    assert "agents/fx-agent.agent.md" not in files
    assert "fx-agent" not in json.loads(files[".cursor-plugin/plugin.json"]).get("agents", [])
    [line] = export_notes("cursor", bundle)
    assert "left out agent fx-agent (not exported to cursor)" in line


def test_cursor_keeps_tools_as_before_and_says_they_are_not_confirmed() -> None:
    agent = AgentAsset(name="fx-agent", description="d", body="Body\n", tools=("Read",))
    bundle = _bundle(agent)

    files = _emit("cursor", bundle)

    assert "  - Read\n" in files["agents/fx-agent.agent.md"]
    assert json.loads(files[".cursor-plugin/plugin.json"])["agents"] == ["fx-agent"]
    [line] = export_notes("cursor", bundle)
    assert "fx-agent" in line and "not confirmed" in line


@pytest.mark.parametrize(
    "agent",
    [
        AgentAsset(name="fx-agent", description="d", body="Body\n", tools=("read",)),
        AgentAsset(name="fx-agent", description="d", body="Body\n", disallowed_tools=("bash",)),
        AgentAsset(name="fx-agent", description="d", body="Body\n", permission_mode="plan"),
        AgentAsset(name="fx-agent", description="d", body="Body\n", no_tools=True),
    ],
)
def test_opencode_leaves_out_agents_whose_tools_its_file_cannot_take(agent: AgentAsset) -> None:
    # opencode 1.17.11 rejects a tools list in an agent file ("Expected object"),
    # and that makes its whole config invalid, so no tool limit is written.
    bundle = _bundle(agent)

    assert _agent_files("opencode", _emit("opencode", bundle)) == []
    [line] = export_notes("opencode", bundle)
    assert "left out agent fx-agent (not exported to opencode)" in line


def test_opencode_writes_an_agent_with_no_limit_as_before() -> None:
    agent = AgentAsset(name="fx-agent", description="d", body="Body\n")

    assert _agent_files("opencode", _emit("opencode", _bundle(agent))) == [".opencode/agents/fx-agent.md"]
    assert export_notes("opencode", _bundle(agent)) == []


@pytest.mark.parametrize(
    "agent",
    [
        AgentAsset(name="fx-agent", description="d", body="Body\n", disallowed_tools=("Bash",)),
        AgentAsset(name="fx-agent", description="d", body="Body\n", no_tools=True),
    ],
)
def test_pi_leaves_out_what_it_cannot_confirm_and_names_it(agent: AgentAsset) -> None:
    bundle = _bundle(agent)

    assert "AGENTS.md" not in _emit("pi", bundle)
    [line] = export_notes("pi", bundle)
    assert "left out agent fx-agent (not exported to pi)" in line


def test_pi_keeps_tools_as_before_and_says_they_are_not_confirmed() -> None:
    bundle = _bundle(AgentAsset(name="fx-agent", description="d", body="Body\n", tools=("Read",)))

    assert "  - Read\n" in _emit("pi", bundle)["AGENTS.md"]
    [line] = export_notes("pi", bundle)
    assert "fx-agent" in line and "not confirmed" in line


@pytest.mark.parametrize(
    "agent",
    [
        AgentAsset(name="fx-agent", description="d", body="Body\n", tools=("Read",)),
        AgentAsset(name="fx-agent", description="d", body="Body\n", disallowed_tools=("Bash",)),
        AgentAsset(name="fx-agent", description="d", body="Body\n", permission_mode="plan"),
        AgentAsset(name="fx-agent", description="d", body="Body\n", no_tools=True),
        AgentAsset(name="fx-agent", description="d", body="Body\n", reported_settings=("x is not a setting cisternal reads",)),
    ],
)
def test_antigravity_still_leaves_out_every_limited_agent(agent: AgentAsset) -> None:
    bundle = _bundle(agent)

    assert [name for name, _ in antigravity_agent_skips(bundle)] == ["fx-agent"]
    assert "agents/fx-agent.md" not in AntigravityEmitter().emit(bundle)


@pytest.mark.parametrize("surface", SURFACES)
def test_an_agent_with_no_limit_is_written_as_before(surface: str) -> None:
    agent = AgentAsset(name="fx-agent", description="d", body="Body\n", model="haiku")
    bundle = _bundle(agent)

    files = _emit(surface, bundle)

    assert export_notes(surface, bundle) == []
    assert _agent_files(surface, files) != []


def test_a_limit_from_the_file_is_carried_or_named_on_every_surface(tmp_path: Path) -> None:
    bundle = _bundle(_load(tmp_path, HEAD + "tools: Read\ndisallowedTools: Bash\n" + BODY))

    # Claude carries both settings; every other surface leaves the agent out or says what it cannot confirm.
    assert "  - Bash\n" in _front(_emit("claude", bundle), "agents/fx-agent.md")
    assert export_notes("claude", bundle) == []
    for surface in ("copilot", "cursor", "opencode", "pi"):
        assert export_notes(surface, bundle) != [], surface


# --- snapshots ---------------------------------------------------------------


def test_new_settings_round_trip_through_a_snapshot(tmp_path: Path) -> None:
    agent = _load(tmp_path, HEAD + "tools: Read\ndisallowedTools: Bash\npermissionMode: plan\nsomethingNew: 1\n" + BODY)
    bundle = _bundle(agent)

    assert loads_snapshot(dumps_snapshot(bundle)) == bundle


def test_new_settings_are_written_only_when_set() -> None:
    plain = _bundle(AgentAsset(name="fx-agent", description="d", body="Body\n"))
    text = dumps_snapshot(plain)

    for key in ("no_tools", "disallowed_tools", "permission_mode", "reported_settings"):
        assert key not in text


def test_an_older_snapshot_with_a_limit_stays_left_out_for_claude() -> None:
    old = _bundle(AgentAsset(name="fx-agent", description="d", body="Body\n", tools=("read",)))
    doc = json.loads(dumps_snapshot(old))
    for agent in doc["bundle"]["agents"]:
        agent.pop("unread_limits", None)
        agent["tools"] = []
        agent["unread_limits"] = ["disallowedTools"]

    [loaded] = loads_snapshot(json.dumps(doc)).agents

    assert _agent_files("claude", _emit("claude", _bundle(loaded))) == []


@pytest.mark.parametrize("surface", ["claude", "copilot", "cursor", "opencode", "pi"])
def test_a_snapshot_from_before_limits_keeps_its_agents_and_says_so(surface: str) -> None:
    """An upgrade must not make agents vanish from surfaces that always had them."""
    agent = AgentAsset(name="fx-agent", description="d", body="Body\n")
    doc = json.loads(dumps_snapshot(_bundle(agent)))
    for stored in doc["bundle"]["agents"]:
        del stored["unread_limits"]  # as written before the field existed

    old = loads_snapshot(json.dumps(doc))

    assert _emit(surface, old) == _emit(surface, _bundle(agent))
    assert [n for n in export_notes(surface, old) if "assets snapshot" in n]
    assert [name for name, _ in antigravity_agent_skips(old)] == ["fx-agent"]


# --- what the commands print: once per run ----------------------------------

PERMISSION_LEFT_OUT = "left out agent fx-agent (not exported to claude)"


@pytest.fixture
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from cisternal.registration.registry import clear_registry

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.chdir(tmp_path)
    clear_registry()
    return home


def _run_cli(args: list[str]) -> None:
    from cisternal.cli import app

    try:
        app(args)
    except SystemExit as exc:
        assert not exc.code, exc.code


def test_assets_export_prints_a_left_out_agent_once(
    tmp_path: Path, _home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _repo(tmp_path / "repo", HEAD + "permissionMode: plan\n" + BODY)

    _run_cli(["assets", "export", "--surface", "claude", "--manifest", str(manifest), "--out", str(tmp_path / "o")])

    assert capsys.readouterr().out.count(PERMISSION_LEFT_OUT) == 1


def test_assets_export_dry_run_prints_a_left_out_agent_once(
    tmp_path: Path, _home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _repo(tmp_path / "repo", HEAD + "permissionMode: plan\n" + BODY)

    _run_cli([
        "assets", "export", "--surface", "claude", "--manifest", str(manifest),
        "--out", str(tmp_path / "o"), "--dry-run",
    ])

    assert capsys.readouterr().out.count(PERMISSION_LEFT_OUT) == 1


def _plugin_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    import importlib

    from cisternal.plugin import PluginSpec, plugin_app

    (tmp_path / "site" / "fx_limits").mkdir(parents=True)
    (tmp_path / "site" / "fx_limits" / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path / "site"))
    importlib.invalidate_caches()
    return plugin_app(PluginSpec(name="fx-plugin", package="fx_limits", version="1.0.0", cli="fx"))


def test_plugin_export_prints_a_left_out_agent_once(
    tmp_path: Path, _home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _repo(tmp_path / "repo", HEAD + "permissionMode: plan\n" + BODY)
    plugin = _plugin_app(tmp_path, monkeypatch)

    try:
        plugin(["export", "claude", "--out", str(tmp_path / "p"), "--manifest", str(manifest)])
    except SystemExit as exc:
        assert not exc.code, exc.code

    assert capsys.readouterr().out.count(PERMISSION_LEFT_OUT) == 1


@pytest.mark.parametrize("verb", ["install", "update"])
def test_plugin_install_and_update_dry_run_print_a_left_out_agent_once(
    tmp_path: Path, _home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    verb: str,
) -> None:
    manifest = _repo(tmp_path / "repo", HEAD + "permissionMode: plan\n" + BODY)
    plugin = _plugin_app(tmp_path, monkeypatch)

    try:
        plugin([verb, "claude", "--manifest", str(manifest), "--dry-run", "--claude-bin", str(tmp_path / "no-claude")])
    except SystemExit:
        pass  # a refusal (no marketplace configured) is fine; the note must still print once

    assert capsys.readouterr().out.count(PERMISSION_LEFT_OUT) == 1


def test_assets_publish_shared_prints_a_left_out_agent_once(
    tmp_path: Path, _home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _repo(tmp_path / "repo", HEAD + "permissionMode: plan\n" + BODY)
    marketplace = tmp_path / "market"
    marketplace.mkdir()
    (marketplace / ".claude-plugin").mkdir()
    (marketplace / ".claude-plugin" / "marketplace.json").write_text(
        '{"name": "fx-market", "plugins": []}', encoding="utf-8"
    )

    _run_cli([
        "assets", "publish-shared", "--manifest", str(manifest), "--marketplace", str(marketplace),
    ])

    assert capsys.readouterr().out.count(PERMISSION_LEFT_OUT) == 1


def test_assets_install_dry_run_prints_a_left_out_agent_once(
    tmp_path: Path, _home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _repo(tmp_path / "repo", HEAD + "permissionMode: plan\n" + BODY)
    manifest.write_text(manifest.read_text(encoding="utf-8") + '\n[plugin.marketplace]\nname = "fx-market"\n', encoding="utf-8")

    _run_cli([
        "assets", "install", "--manifest", str(manifest), "--out", str(tmp_path / "o"),
        "--dry-run", "--claude-bin", str(tmp_path / "no-such-claude"),
    ])

    assert capsys.readouterr().out.count(PERMISSION_LEFT_OUT) == 1
