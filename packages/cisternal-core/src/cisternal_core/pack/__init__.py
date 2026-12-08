"""Stdlib-only ``alynxr.unit_pack/1`` unit packer and random-access reader (Unix-only)."""

from __future__ import annotations

from pathlib import Path

from cisternal_core.pack._node import (
    INDEX_SCHEMA,
    PACK_FILE,
    PACK_FORMAT,
    PACK_INDEX,
    PACK_LOCK,
    PACK_TELEMETRY_SCHEMA,
    PACKER,
    RECORD_SCHEMA,
    STORAGE_SCHEMA,
    UNIT_RECORD,
    CodecUnavailable,
    LockUnavailable,
    UnitPackRefused,
    collect_loose_members,
    compute_record_digest,
    digest_of_members,
    find_packed_unit,
    is_packed,
    is_plain_relpath,
    list_unit_members,
    local_only_lock_reason,
    mount_of,
    pack_sweep,
    pack_unit,
    read_unit_member,
    record_problem,
    register_telemetry_hook,
    storage_files,
    unit_content_digest,
    verify_pack_blob,
    verify_unit_metadata,
    verify_unit_pack,
    write_unit_record,
)

__all__ = [
    "INDEX_SCHEMA",
    "PACKER",
    "PACK_FILE",
    "PACK_FORMAT",
    "PACK_INDEX",
    "PACK_LOCK",
    "PACK_TELEMETRY_SCHEMA",
    "RECORD_SCHEMA",
    "STORAGE_SCHEMA",
    "UNIT_RECORD",
    "CodecUnavailable",
    "LockUnavailable",
    "UnitPackRefused",
    "collect_loose_members",
    "compute_record_digest",
    "digest_of_members",
    "find_packed_unit",
    "is_packed",
    "is_plain_relpath",
    "list_unit_members",
    "local_only_lock_reason",
    "mount_of",
    "node_source",
    "pack_sweep",
    "pack_unit",
    "read_unit_member",
    "record_problem",
    "register_telemetry_hook",
    "storage_files",
    "unit_content_digest",
    "verify_pack_blob",
    "verify_unit_metadata",
    "verify_unit_pack",
    "write_unit_record",
]


def node_source() -> str:
    """Source text of the stdlib-only core, for embedding in a rendered cluster script."""
    return Path(__file__).with_name("_node.py").read_text(encoding="utf-8")
