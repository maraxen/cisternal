"""The opencode export is read by the installed opencode (debt 3414).

`opencode debug config` runs offline with an empty HOME, and the export is the
project config in a temp directory. The real opencode configuration is never
read or written. Skipped when opencode is not installed.

opencode 1.17.11 rejects ``mcp.servers`` (exit 1) and accepts the flat
``mcp.<name>`` form, so the exporter must keep the flat form.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from cisternal.assets.bundle import AssetBundle, BundleMetadata, McpAsset
from cisternal.export.opencode import OpenCodeEmitter
from cisternal.export.write import write_bundle

pytestmark = pytest.mark.skipif(shutil.which("opencode") is None, reason="opencode is not installed")


def _bundle() -> AssetBundle:
    return AssetBundle(
        metadata=BundleMetadata(name="oc-probe", version="0.1.0"),
        mcp_servers=(
            McpAsset(name="fixture-local", command=("fixture-server", "--stdio")),
            McpAsset(name="fixture-remote", command=("https://fixture.invalid/mcp",)),
        ),
    )


def test_exporter_writes_flat_mcp_form() -> None:
    config = json.loads(OpenCodeEmitter().emit(_bundle())["opencode.json"])

    assert set(config["mcp"]) == {"fixture-local", "fixture-remote"}
    assert "servers" not in config["mcp"]


def test_opencode_debug_config_lists_every_server(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write_bundle(OpenCodeEmitter().emit(_bundle()), project)
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "TERM": "dumb"}

    result = subprocess.run(  # noqa: S603
        ["opencode", "debug", "config"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    listed = json.loads(result.stdout)["mcp"]
    assert set(listed) == {"fixture-local", "fixture-remote"}
