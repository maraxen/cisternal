"""Tests for JCodeEmitter (debt 3416: write the files jcode reads)."""

from __future__ import annotations

import json

from cisternal.assets.bundle import (
    AgentAsset,
    AssetBundle,
    BundleMetadata,
    MarketplaceAsset,
    McpAsset,
    SkillAsset,
)
from cisternal.export.jcode import JCodeEmitter, jcode_skips


def _full_bundle() -> AssetBundle:
    return AssetBundle(
        metadata=BundleMetadata(name="full-jcode", version="2.0.0", description="Desc"),
        agents=(AgentAsset(name="bot", description="Bot agent", body="Bot body"),),
        skills=(
            SkillAsset(
                name="refactor",
                description="Refactoring",
                body="Refactor steps",
                resources=(("references/rules.md", "Rule 1"),),
            ),
        ),
        mcp_servers=(
            McpAsset(
                name="db-server",
                command=("praxia-db", "serve"),
                env=(("DB_URL", "sqlite:///test.db"),),
            ),
        ),
        marketplace=MarketplaceAsset(name="jcode-market", owner_name="Owner"),
    )


def test_jcode_emit_empty_bundle_writes_nothing() -> None:
    bundle = AssetBundle(metadata=BundleMetadata(name="empty-jcode", version="1.0.0"))

    assert JCodeEmitter().emit(bundle) == {}


def test_jcode_writes_no_plugin_manifest_marketplace_or_agents() -> None:
    """Owner decision A: jcode 0.81.1 reads none of these, so none is written."""
    files = JCodeEmitter().emit(_full_bundle())

    assert "plugin.json" not in files
    assert "marketplace.json" not in files
    assert not any(path.startswith("agents/") for path in files)


def test_jcode_writes_only_paths_jcode_reads() -> None:
    files = JCodeEmitter().emit(_full_bundle())

    for path in files:
        assert path == ".jcode/mcp.json" or path.startswith(".jcode/skills/"), path


def test_jcode_skill_and_resources_under_jcode_skills() -> None:
    files = JCodeEmitter().emit(_full_bundle())

    assert "Refactor steps" in files[".jcode/skills/refactor/SKILL.md"]
    assert files[".jcode/skills/refactor/references/rules.md"] == "Rule 1"
    assert not any(path.startswith("skills/") for path in files)


def test_jcode_mcp_entry_shape() -> None:
    files = JCodeEmitter().emit(_full_bundle())

    mcp_config = json.loads(files[".jcode/mcp.json"])
    server = mcp_config["mcpServers"]["db-server"]
    assert server["command"] == "praxia-db"
    assert server["args"] == ["serve"]
    assert server["env"] == {"DB_URL": "sqlite:///test.db"}


def test_jcode_mcp_single_token_no_env() -> None:
    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        mcp_servers=(McpAsset(name="single", command=("server-bin",)),),
    )
    files = JCodeEmitter().emit(bundle)

    server = json.loads(files[".jcode/mcp.json"])["mcpServers"]["single"]
    assert server == {"command": "server-bin"}


def test_jcode_mcp_without_command_is_left_out_and_reported() -> None:
    bundle = AssetBundle(
        metadata=BundleMetadata(name="p", version="1.0.0"),
        mcp_servers=(McpAsset(name="empty", command=()),),
    )

    assert ".jcode/mcp.json" not in JCodeEmitter().emit(bundle)
    lines = jcode_skips(bundle)
    assert any("empty" in line and "command" in line for line in lines)


def test_jcode_skips_name_agents_and_marketplace() -> None:
    lines = jcode_skips(_full_bundle())

    assert any(line.startswith("left out agent bot") for line in lines)
    assert any("marketplace" in line for line in lines)
    assert not any("refactor" in line for line in lines)
    assert not any("db-server" in line for line in lines)


def test_jcode_purity_and_determinism() -> None:
    bundle = AssetBundle(
        metadata=BundleMetadata(name="jcode-test", version="1.0.0"),
        skills=(SkillAsset(name="s", body="skill body"),),
    )
    emitter = JCodeEmitter()

    files1 = emitter.emit(bundle)
    files2 = emitter.emit(bundle)
    assert files1 == files2

    for path in files1:
        assert "\\" not in path

