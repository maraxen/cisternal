"""Parity JSON Schema loading and byte-for-byte sync check against bathos."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from cisternal_core import schemas

EXPECTED_SCHEMAS = (
    "cell_evidence.v1.json",
    "parity_declaration.v1.json",
    "parity_report.v1.json",
    "parity_result.v1.json",
)


def _find_bathos_schemas_dir() -> Path | None:
    env_dir = os.environ.get("BATHOS_SCHEMAS_DIR")
    if env_dir:
        p = Path(env_dir)
        return p if p.is_dir() else None
    here = Path(__file__).resolve()
    for ancestor in here.parents:
        candidate = ancestor / "bathos" / "src" / "bathos" / "schemas"
        if candidate.is_dir():
            return candidate
    return None


def test_all_published_schemas_exist_and_parse() -> None:
    assert tuple(schemas.SCHEMA_NAMES) == EXPECTED_SCHEMAS
    for name in EXPECTED_SCHEMAS:
        raw = schemas.read_schema_bytes(name)
        assert len(raw) > 0
        doc = schemas.load_schema(name)
        assert isinstance(doc, dict)
        assert "$schema" in doc
        assert "$id" in doc
        # Also allow stem without .json suffix
        assert schemas.load_schema(name.removesuffix(".json")) == doc


def test_unknown_schema_name_is_rejected() -> None:
    with pytest.raises(ValueError, match="Unknown parity schema"):
        schemas.read_schema_bytes("../secrets.json")


def test_schemas_byte_for_byte_sync_with_bathos() -> None:
    bathos_dir = _find_bathos_schemas_dir()
    if bathos_dir is None:
        pytest.skip("sibling bathos checkout not present in this environment")
    bathos_files = sorted(p.name for p in bathos_dir.glob("*.v1.json"))
    assert bathos_files == list(EXPECTED_SCHEMAS)
    for name in EXPECTED_SCHEMAS:
        cisternal_bytes = schemas.read_schema_bytes(name)
        bathos_bytes = (bathos_dir / name).read_bytes()
        assert cisternal_bytes == bathos_bytes, (
            f"Schema drift detected for {name}: cisternal-core copy differs from {bathos_dir / name}"
        )
