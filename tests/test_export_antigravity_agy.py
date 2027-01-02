"""Antigravity export validated by the installed agy (offline, isolated HOME).

Runs only `agy plugin validate --json`. The HOME is an empty temp directory, so
the real ~/.gemini is never read or written. Skipped when agy is not installed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from cisternal.assets.bundle import AgentAsset, AssetBundle, BundleMetadata, SkillAsset
from cisternal.export.antigravity import AntigravityEmitter
from cisternal.export.write import write_bundle

pytestmark = pytest.mark.skipif(shutil.which("agy") is None, reason="agy is not installed")


def test_agy_validates_exported_agents_with_isolated_home(tmp_path: Path) -> None:
    bundle = AssetBundle(
        metadata=BundleMetadata(
            name="agy-export-probe",
            version="0.1.0",
            description="Invented fixture for the export test",
        ),
        agents=(
            AgentAsset(
                name="fixture-agent",
                description="Fixture agent with no tool limit",
                body="Answer briefly.\n",
            ),
        ),
        skills=(SkillAsset(name="fixture-skill", description="Fixture", body="Do the thing.\n"),),
    )
    plugin_dir = tmp_path / "plugin"
    write_bundle(AntigravityEmitter().emit(bundle), plugin_dir)
    assert (plugin_dir / "agents" / "fixture-agent.md").is_file()

    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "TERM": "dumb"}
    result = subprocess.run(  # noqa: S603
        ["agy", "plugin", "validate", "--json", str(plugin_dir)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    report = json.loads(result.stdout)
    errors = [f for f in report["findings"] if f["severity"] == "error"]
    assert errors == []
    assert report["components"]["agents"] == 1
