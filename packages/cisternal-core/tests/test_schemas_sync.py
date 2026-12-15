"""Parity JSON Schema loading and byte-for-byte sync check against bathos."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from cisternal_core import __version__, schemas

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


def _validate_use_nc_constraints(use_obj: dict[str, Any], use_items_schema: dict[str, Any]) -> bool:
    """Validate use-level required, anyOf, not, and negative_controls item rules from the JSON Schema."""
    for req_key in use_items_schema["required"]:
        if req_key not in use_obj:
            return False

    any_of = use_items_schema["anyOf"]
    if not any(all(k in use_obj for k in branch["required"]) for branch in any_of):
        return False

    not_req = use_items_schema["not"]["required"]
    if all(k in use_obj for k in not_req):
        return False

    props = use_items_schema["properties"]
    if "negative_control" in use_obj:
        nc = use_obj["negative_control"]
        nc_schema = props["negative_control"]
        if not isinstance(nc, dict):
            return False
        if not all(isinstance(nc.get(k), str) and len(nc[k]) >= 1 for k in nc_schema["required"]):
            return False

    if "negative_controls" in use_obj:
        ncs = use_obj["negative_controls"]
        ncs_schema = props["negative_controls"]
        item_schema = ncs_schema["items"]
        if not isinstance(ncs, list) or len(ncs) < ncs_schema["minItems"]:
            return False
        for entry in ncs:
            if not isinstance(entry, dict):
                return False
            for k in item_schema["required"]:
                if not isinstance(entry.get(k), str) or len(entry[k]) < 1:
                    return False

    return True


def test_version_is_0_1_1() -> None:
    assert __version__ == "0.1.1"


def test_parity_declaration_schema_supports_singular_or_plural_negative_controls() -> None:
    doc = schemas.load_schema("parity_declaration.v1.json")
    use_items = doc["properties"]["use"]["items"]

    assert "negative_control" not in use_items["required"]
    assert use_items["anyOf"] == [
        {"required": ["negative_control"]},
        {"required": ["negative_controls"]},
    ]
    assert use_items["not"] == {"required": ["negative_control", "negative_controls"]}

    nc_plural = use_items["properties"]["negative_controls"]
    assert nc_plural["type"] == "array"
    assert nc_plural["minItems"] == 1
    assert nc_plural["items"]["required"] == ["id", "kind", "impl", "expect"]
    for field in ("id", "kind", "impl", "expect"):
        assert nc_plural["items"]["properties"][field] == {"type": "string", "minLength": 1}

    base_use: dict[str, Any] = {
        "id": "u1",
        "purpose": "Check parity",
        "output_type": "array",
        "quantity": "rmsd",
        "parity_kind": "approximate",
        "metric": {"id": "kabsch_rmsd", "impl": "file:m.py:f@" + ("0" * 64)},
        "judgement_id": "jdg_123",
    }
    singular_nc = {"kind": "shift", "impl": "nc.py", "expect": "fail"}
    plural_ncs = [{"id": "nc1", "kind": "shift", "impl": "nc1.py", "expect": "fail"}]

    assert _validate_use_nc_constraints({**base_use, "negative_control": singular_nc}, use_items)
    assert _validate_use_nc_constraints({**base_use, "negative_controls": plural_ncs}, use_items)
    assert not _validate_use_nc_constraints(dict(base_use), use_items)
    assert not _validate_use_nc_constraints(
        {**base_use, "negative_control": singular_nc, "negative_controls": plural_ncs},
        use_items,
    )
    assert not _validate_use_nc_constraints({**base_use, "negative_controls": []}, use_items)
    assert not _validate_use_nc_constraints(
        {**base_use, "negative_controls": [{"kind": "shift", "impl": "nc1.py", "expect": "fail"}]},
        use_items,
    )
