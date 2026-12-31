"""Antigravity install refuses duplicate MCP names before any write (debt 3722).

Every test uses an invented home under tmp_path. The real Antigravity home is
never read. agy is never run: `_cli` is replaced with a recorder.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cisternal.assets.bundle import AgentAsset, AssetBundle, BundleMetadata, McpAsset, SkillAsset
from cisternal.plugin import app as plugin_app
from cisternal.plugin.shared import antigravity_clashes


def _bundle(**kwargs: object) -> AssetBundle:
    return AssetBundle(metadata=BundleMetadata(name="fixture-tool", version="1.0.0"), **kwargs)


def _mcp(name: str) -> McpAsset:
    return McpAsset(name=name, command=("fixture-server", "--stdio"), env=(("TOKEN", "s3cret-value"),))


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _snapshot(home: Path) -> set[str]:
    return {str(p.relative_to(home)) for p in home.rglob("*")}


def test_mcp_name_in_user_config_is_a_clash(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "config" / "mcp_config.json",
        {"mcpServers": {"shared-srv": {"command": "other"}}},
    )
    bundle = _bundle(mcp_servers=(_mcp("shared-srv"),))

    report = antigravity_clashes(bundle, tmp_path)

    assert [(c.kind, c.name) for c in report.mcp] == [("mcp", "shared-srv")]
    assert report.mcp[0].where == str(tmp_path / "config" / "mcp_config.json")
    assert report.unknown == ()


def test_mcp_name_in_another_plugin_is_a_clash(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "config" / "plugins" / "other-plugin" / "mcp_config.json",
        {"mcpServers": {"shared-srv": {"command": "other"}}},
    )
    bundle = _bundle(mcp_servers=(_mcp("shared-srv"),))

    report = antigravity_clashes(bundle, tmp_path)

    assert [c.name for c in report.mcp] == ["shared-srv"]
    assert report.mcp[0].where.endswith("other-plugin/mcp_config.json")


def test_reinstalling_the_same_plugin_is_not_a_clash(tmp_path: Path) -> None:
    _write_json(
        tmp_path / "config" / "plugins" / "fixture-tool" / "mcp_config.json",
        {"mcpServers": {"fixture-srv": {"command": "fixture-server"}}},
    )
    bundle = _bundle(mcp_servers=(_mcp("fixture-srv"),))

    report = antigravity_clashes(bundle, tmp_path)

    assert report.mcp == ()
    assert report.unknown == ()


def test_skill_and_agent_clashes_are_reported_not_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = tmp_path / "config" / "plugins" / "other-plugin"
    (plugin / "skills" / "dup-skill").mkdir(parents=True)
    (plugin / "skills" / "dup-skill" / "SKILL.md").write_text("x", encoding="utf-8")
    (plugin / "agents").mkdir(parents=True)
    (plugin / "agents" / "dup-agent.md").write_text("x", encoding="utf-8")
    (tmp_path / "config" / "skills" / "dup-user-skill").mkdir(parents=True)
    bundle = _bundle(
        skills=(
            SkillAsset(name="dup-skill", description="d", body="b"),
            SkillAsset(name="dup-user-skill", description="d", body="b"),
        ),
        agents=(AgentAsset(name="dup-agent", description="d", body="b"),),
    )

    report = antigravity_clashes(bundle, tmp_path)
    plugin_app._report_antigravity_clashes(bundle, tmp_path)  # must not raise

    assert report.mcp == ()
    assert sorted((c.kind, c.name) for c in report.other) == [
        ("agent", "dup-agent"),
        ("skill", "dup-skill"),
        ("skill", "dup-user-skill"),
    ]
    out = capsys.readouterr().out
    assert "dup-agent" in out and "dup-skill" in out and "dup-user-skill" in out


def test_unreadable_file_is_unknown_not_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "config" / "mcp_config.json"
    broken.parent.mkdir(parents=True)
    broken.write_text("{not json", encoding="utf-8")
    bundle = _bundle(mcp_servers=(_mcp("fixture-srv"),))

    report = antigravity_clashes(bundle, tmp_path)
    plugin_app._report_antigravity_clashes(bundle, tmp_path)  # unknown does not refuse

    assert report.unknown == (str(broken),)
    assert "unknown:" in capsys.readouterr().out


def test_mcp_clash_refuses_with_file_and_server_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_file = tmp_path / "config" / "mcp_config.json"
    _write_json(config_file, {"mcpServers": {"shared-srv": {"command": "other"}}})
    bundle = _bundle(mcp_servers=(_mcp("shared-srv"),))

    with pytest.raises(plugin_app.PluginError, match="duplicate MCP server"):
        plugin_app._report_antigravity_clashes(bundle, tmp_path)

    out = capsys.readouterr().out
    assert "shared-srv" in out
    assert str(config_file) in out
    assert "Remove it" in out


def test_refusal_writes_nothing_and_runs_no_agy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_json(
        tmp_path / "config" / "mcp_config.json",
        {"mcpServers": {"shared-srv": {"command": "other"}}},
    )
    before = _snapshot(tmp_path)
    calls: list[list[str]] = []

    def record(argv: list[str], **_kwargs: object) -> object:
        calls.append(argv)
        raise AssertionError("agy must not run after a refusal")

    monkeypatch.setattr(plugin_app, "_cli", record)
    bundle = _bundle(mcp_servers=(_mcp("shared-srv"),))

    with pytest.raises(plugin_app.PluginError):
        plugin_app.antigravity_install(
            bundle, agy_bin="agy", require_installed=False, home=tmp_path
        )

    assert calls == []
    assert _snapshot(tmp_path) == before


def test_findings_never_print_env_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_json(
        tmp_path / "config" / "plugins" / "other-plugin" / "mcp_config.json",
        {"mcpServers": {"shared-srv": {"command": "x", "env": {"TOKEN": "s3cret-value"}}}},
    )
    bundle = _bundle(mcp_servers=(_mcp("shared-srv"),))

    with pytest.raises(plugin_app.PluginError):
        plugin_app._report_antigravity_clashes(bundle, tmp_path)

    assert "s3cret-value" not in capsys.readouterr().out
