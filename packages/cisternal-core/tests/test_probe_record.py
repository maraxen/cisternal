"""Additional JAX-free ProbeRecord schema, multi-replica, and disk round-trip tests."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from cisternal_core.probe import (
    ClaimValidityError,
    ProbeRecord,
    probe_record_json_schema,
)


def test_claims_and_record_load_without_jax_or_numpy() -> None:
    import subprocess

    src_dir = Path(__file__).resolve().parents[1] / "src"
    code = f"""
import sys
sys.path.insert(0, {str(src_dir)!r})
from cisternal_core.probe import claims, record
assert "jax" not in sys.modules
assert "numpy" not in sys.modules
assert claims.CONTRACT_VERSION == "3.0"
assert claims.probe_contract_version == "3.0"
assert record.ProbeRecord(probe_id="p", stage=0, n_atoms=1, platform="cpu").probe_contract_version == "3.0"
"""
    proc = subprocess.run([os.path.realpath(sys.executable), "-I", "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    schema = probe_record_json_schema()
    assert schema["properties"]["contract_version"]["default"] == "3.0"
    assert "probe_contract_version" in schema["properties"]


def test_existing_prolix_xtrax_record_json_deserializes_cleanly(tmp_path: Path) -> None:
    """Existing 3.0 prolix/xtrax JSON (without newer minor fields) must still deserialize."""
    legacy_payload = {
        "probe_id": "prolix-bench-1",
        "stage": 2,
        "n_atoms": 12000,
        "platform": "gpu",
        "git_sha": "0123456789abcdef0123456789abcdef01234567",
        "timestamp": "2026-08-24T12:00:00+00:00",
        "x64_enabled": False,
        "jax_version": "0.4.30",
        "jaxlib_version": "0.4.30",
        "xla_flags": "",
        "device_kind": "h200",
        "metrics": {"total_step_seconds": 0.012},
        "scopes": {"pme": [0.004, 10], "nb": [0.006, 10]},
        "config": {"mode": "flash"},
        "attribution_method": {"pme": "named_scope", "nb": "named_scope"},
        "contract_version": "3.0",
    }
    path = tmp_path / "legacy_probe.json"
    path.write_text(json.dumps(legacy_payload), encoding="utf-8")
    rec = ProbeRecord.read(path)
    assert rec.probe_id == "prolix-bench-1"
    assert rec.contract_version == "3.0"
    assert rec.probe_contract_version == "3.0"
    assert rec.num_replicas == 1
    assert rec.replica_id is None


def test_write_read_and_restamp_git_sha(tmp_path: Path) -> None:
    rec = ProbeRecord(
        probe_id="p1",
        stage=1,
        n_atoms=100,
        platform="cpu",
        git_sha="unknown",
        metrics={"n_executions": 1, "n_compilations": 1, "n_jit_traces": 1},
    )
    path = tmp_path / "sub" / "probe.json"
    rec.write(path)
    restamped = ProbeRecord.restamp_git_sha(path, "deadbeef" * 5)
    assert restamped.git_sha == "deadbeef" * 5
    assert ProbeRecord.read(path).git_sha == "deadbeef" * 5


def test_multi_replica_and_bucket_guards() -> None:
    with pytest.raises(ClaimValidityError):
        ProbeRecord(probe_id="p", stage=0, n_atoms=10, platform="cpu", num_replicas=0)
    with pytest.raises(ClaimValidityError):
        ProbeRecord(
            probe_id="p", stage=0, n_atoms=10, platform="cpu", num_replicas=2, replica_id=2
        )
    with pytest.raises(ClaimValidityError):
        ProbeRecord(
            probe_id="p",
            stage=0,
            n_atoms=10,
            platform="cpu",
            bucket_index=10,
            bucket_capacity=8,
        )
