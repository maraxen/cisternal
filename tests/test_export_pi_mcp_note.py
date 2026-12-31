"""The pi export says that `pi install` does not carry MCP servers (debt 3415).

The statement comes from pi's docs. It was not tried with pi, and the test says so.
"""

from __future__ import annotations

from cisternal.assets.bundle import AssetBundle, BundleMetadata, McpAsset
from cisternal.export.pi import PiEmitter, pi_mcp_note


def _bundle(*, with_mcp: bool) -> AssetBundle:
    servers = (McpAsset(name="fixture-srv", command=("fixture-server",)),) if with_mcp else ()
    return AssetBundle(metadata=BundleMetadata(name="pi-probe", version="1.0.0"), mcp_servers=servers)


def test_pi_mcp_note_names_both_copy_targets_and_the_source() -> None:
    note = pi_mcp_note(_bundle(with_mcp=True))

    assert note is not None
    assert "pi install" in note
    assert ".pi/mcp.json" in note
    assert "~/.pi/agent/mcp.json" in note
    assert "docs" in note
    assert "not tried with pi" in note
    assert "\n" not in note


def test_pi_mcp_note_absent_without_servers() -> None:
    assert pi_mcp_note(_bundle(with_mcp=False)) is None


def test_pi_export_files_unchanged_by_the_note() -> None:
    """The note changes what is printed, not what is written."""
    files = PiEmitter().emit(_bundle(with_mcp=True))

    assert ".pi/mcp.json" in files
    assert "package.json" in files
