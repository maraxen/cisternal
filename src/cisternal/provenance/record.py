"""Versioned git-provenance record: schema, (de)serialization, and local state storage.

`ProvenanceRecord` is the schema shared by every consumer in the Praxia tool
family that needs to know "what code produced this" -- originally designed
and shipped in myxcel (see myxcel's
`.praxia/docs/specs/260820_bathos-git-provenance-sidecar-spec.md`) as the
handoff between a push-time capture (myxcel, this record's writer) and a
run-time reader with no live `.git` to inspect (bathos, via `channels.py` in
this package). Moved here so writer and reader share one schema instead of
two independently-maintained copies of the same contract -- the myxcel spec's
own pre-mortem flagged silent schema drift between the two as the most likely
long-term failure mode of the split-implementation version.

`ProvenanceRecord` is deliberately mutable (unlike most of cisternal's other
dataclasses): `resolve_submit_provenance`-style callers use
`dataclasses.replace()` to derive a submit-time record from a push-time one
while only changing `capture_stage`/`sync_state`.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal, Mapping, cast

from ._wire_compat import (
    LEGACY_ENV_KEYS,
    LEGACY_PROVENANCE_FILENAME,
    build_legacy_env,
    extract_legacy_env_raw,
    read_legacy_tool_version,
)

PROVENANCE_FILENAME = ".cisternal_provenance.json"
PROVENANCE_FILENAMES: tuple[str, ...] = (PROVENANCE_FILENAME, LEGACY_PROVENANCE_FILENAME)

# v2 = sidecar may embed a tree manifest
MAX_KNOWN_SCHEMA_VERSION = 2

_VALID_PROVENANCE_STATUSES = frozenset({"git", "nogit", "unavailable"})

CANONICAL_ENV_KEYS: dict[str, str] = {
    "schema_version": "CISTERNAL_PROVENANCE_SCHEMA",
    "provenance_status": "CISTERNAL_PROVENANCE_STATUS",
    "git_sha": "CISTERNAL_GIT_SHA",
    "git_branch": "CISTERNAL_GIT_BRANCH",
    "git_dirty": "CISTERNAL_GIT_DIRTY",
    "dirty_content_id": "CISTERNAL_GIT_DIRTY_CONTENT_ID",
    "capture_stage": "CISTERNAL_PROVENANCE_STAGE",
    "sync_state": "CISTERNAL_PROVENANCE_SYNC_STATE",
    "computed_at": "CISTERNAL_PROVENANCE_COMPUTED_AT",
    "provenance_root": "CISTERNAL_PROVENANCE_ROOT",
    "provenance_file": "CISTERNAL_PROVENANCE_FILE",
}


@dataclass
class ProvenanceRecord:
    """Provenance record schema: v1 (sidecar JSON and env vars) + v2 (sidecar may embed tree manifest)."""

    schema_version: int
    provenance_status: Literal["git", "nogit", "unavailable"]
    git_sha: str | None
    git_branch: str | None
    git_dirty: bool | None
    dirty_content_id: str | None
    capture_stage: Literal["push", "submit"]
    sync_state: Literal["verified", "drifted", "unverified"]
    computed_at: str  # RFC 3339 UTC
    provenance_root: str  # absolute remote root
    remote: str  # remote / host profile name
    project: str
    worktree: str | None = None
    tool_version: str = ""
    # JSON form of cisternal.provenance.tree_manifest.TreeManifest; embedded in the sidecar only, never in env.
    tree_manifest: dict | None = None


def to_json_bytes(record: ProvenanceRecord) -> bytes:
    """Serialize record to JSON with sorted keys and trailing newline.

    Omits tree_manifest if None for v1 backward compatibility.
    """
    record_dict = asdict(record)
    # v1 compat: omit tree_manifest key if None
    if record_dict.get("tree_manifest") is None:
        record_dict.pop("tree_manifest", None)
    json_str = json.dumps(record_dict, sort_keys=True, separators=(",", ":"))
    return (json_str + "\n").encode("utf-8")


def _format_env_value(val: object) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "1" if val else "0"
    return str(val)


def to_env(record: ProvenanceRecord, *, include_legacy: bool = True) -> dict[str, str]:
    """Flatten record to ``CISTERNAL_*`` (and optional v0.1.x compat) environment variables."""
    root_stripped = record.provenance_root.rstrip("/")
    canonical_file = f"{root_stripped}/{PROVENANCE_FILENAME}"
    schema_str = str(record.schema_version)
    git_sha_str = _format_env_value(record.git_sha)
    git_branch_str = _format_env_value(record.git_branch)
    git_dirty_str = _format_env_value(record.git_dirty)
    dirty_id_str = _format_env_value(record.dirty_content_id)

    env: dict[str, str] = {
        CANONICAL_ENV_KEYS["schema_version"]: schema_str,
        CANONICAL_ENV_KEYS["provenance_status"]: record.provenance_status,
        CANONICAL_ENV_KEYS["git_sha"]: git_sha_str,
        CANONICAL_ENV_KEYS["git_branch"]: git_branch_str,
        CANONICAL_ENV_KEYS["git_dirty"]: git_dirty_str,
        CANONICAL_ENV_KEYS["dirty_content_id"]: dirty_id_str,
        CANONICAL_ENV_KEYS["capture_stage"]: record.capture_stage,
        CANONICAL_ENV_KEYS["sync_state"]: record.sync_state,
        CANONICAL_ENV_KEYS["computed_at"]: record.computed_at,
        CANONICAL_ENV_KEYS["provenance_root"]: record.provenance_root,
        CANONICAL_ENV_KEYS["provenance_file"]: canonical_file,
    }
    if include_legacy:
        env.update(
            build_legacy_env(
                schema_version=schema_str,
                provenance_status=record.provenance_status,
                git_sha=git_sha_str,
                git_branch=git_branch_str,
                git_dirty=git_dirty_str,
                dirty_content_id=dirty_id_str,
                capture_stage=record.capture_stage,
                sync_state=record.sync_state,
                computed_at=record.computed_at,
                provenance_root=record.provenance_root,
                provenance_file=f"{root_stripped}/{LEGACY_PROVENANCE_FILENAME}",
            )
        )
    return env


def _extract_canonical_env_raw(src: Mapping[str, str]) -> dict[str, str] | None:
    schema_key = CANONICAL_ENV_KEYS["schema_version"]
    if schema_key not in src:
        return None
    return {
        "schema_version": src.get(schema_key, ""),
        "provenance_status": src.get(CANONICAL_ENV_KEYS["provenance_status"], ""),
        "git_sha": src.get(CANONICAL_ENV_KEYS["git_sha"], ""),
        "git_branch": src.get(CANONICAL_ENV_KEYS["git_branch"], ""),
        "git_dirty": src.get(CANONICAL_ENV_KEYS["git_dirty"], ""),
        "dirty_content_id": src.get(CANONICAL_ENV_KEYS["dirty_content_id"], ""),
        "capture_stage": src.get(CANONICAL_ENV_KEYS["capture_stage"], "push"),
        "sync_state": src.get(CANONICAL_ENV_KEYS["sync_state"], "unverified"),
        "computed_at": src.get(CANONICAL_ENV_KEYS["computed_at"], ""),
        "provenance_root": src.get(CANONICAL_ENV_KEYS["provenance_root"], ""),
    }


def _raw_env_with_precedence(src: Mapping[str, str]) -> dict[str, str] | None:
    canonical_schema = CANONICAL_ENV_KEYS["schema_version"] in src
    legacy_schema = LEGACY_ENV_KEYS["schema_version"] in src
    if canonical_schema:
        raw = _extract_canonical_env_raw(src)
        assert raw is not None
        # If both canonical and legacy status/dirty overrides appear in a partial edit,
        # prefer canonical fields when explicitly present, falling back cleanly if empty.
        return raw
    if legacy_schema:
        return extract_legacy_env_raw(src)
    return None


def from_env(env: Mapping[str, str] | None = None) -> ProvenanceRecord | None:
    """Reconstruct a record from ``CISTERNAL_PROVENANCE_*`` (or v0.1.x legacy) env vars."""
    src = env if env is not None else os.environ
    raw = _raw_env_with_precedence(src)
    if raw is None:
        return None

    try:
        schema_version = int(raw["schema_version"])
    except (KeyError, ValueError):
        return None

    status = raw.get("provenance_status", "")
    if status not in _VALID_PROVENANCE_STATUSES:
        return None

    capture_stage = raw.get("capture_stage", "push")
    if capture_stage not in ("push", "submit"):
        return None

    sync_state = raw.get("sync_state", "unverified")
    if sync_state not in ("verified", "drifted", "unverified"):
        return None

    def _opt(key: str) -> str | None:
        v = raw.get(key, "")
        return v or None

    dirty_raw = raw.get("git_dirty", "")
    git_dirty: bool | None = {"1": True, "0": False, "": None}.get(dirty_raw)

    return ProvenanceRecord(
        schema_version=schema_version,
        provenance_status=cast(Literal["git", "nogit", "unavailable"], status),
        git_sha=_opt("git_sha"),
        git_branch=_opt("git_branch"),
        git_dirty=git_dirty,
        dirty_content_id=_opt("dirty_content_id"),
        capture_stage=cast(Literal["push", "submit"], capture_stage),
        sync_state=cast(Literal["verified", "drifted", "unverified"], sync_state),
        computed_at=raw.get("computed_at", ""),
        provenance_root=raw.get("provenance_root", ""),
        remote="",
        project="",
        worktree=None,
    )


def state_record_path(
    remote: str,
    project: str,
    worktree: str | None = None,
    *,
    namespace: str = "cisternal",
) -> Path:
    """Return the path to the local state record for this ``(remote, project[, worktree])``."""
    base_dir = Path.home() / ".local" / "share" / namespace / "provenance" / remote / project
    if worktree is not None:
        return base_dir / f"wt-{worktree}.json"
    return base_dir / "state.json"


def write_state_record(path: Path, record: ProvenanceRecord) -> None:
    """Write the record to path atomically via tmp-file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)

    payload = to_json_bytes(record)
    tmp_path = path.with_suffix(".json.tmp")

    try:
        tmp_path.write_bytes(payload)
        os.replace(tmp_path, path)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_state_record(path: Path) -> ProvenanceRecord | None:
    """Parse the state record from path, returning None on parse failure.

    Tolerant of forward compatibility: accepts schema_version > current, but
    rejects if provenance_status is missing/unrecognized or schema_version is
    absent/non-integer.
    """
    if not path.exists():
        return None

    try:
        payload = path.read_bytes()
        data = json.loads(payload.decode("utf-8"))

        if "provenance_status" not in data:
            return None

        schema_version = data.get("schema_version")
        if not isinstance(schema_version, int):
            return None

        provenance_status = data.get("provenance_status")
        if provenance_status not in _VALID_PROVENANCE_STATUSES:
            return None

        # Parse tree_manifest, accepting only dict; treat non-dict as None
        tree_manifest = data.get("tree_manifest")
        if tree_manifest is not None and not isinstance(tree_manifest, dict):
            tree_manifest = None

        return ProvenanceRecord(
            schema_version=schema_version,
            provenance_status=provenance_status,
            git_sha=data.get("git_sha"),
            git_branch=data.get("git_branch"),
            git_dirty=data.get("git_dirty"),
            dirty_content_id=data.get("dirty_content_id"),
            capture_stage=data.get("capture_stage", "push"),
            sync_state=data.get("sync_state", "verified"),
            computed_at=data.get("computed_at", ""),
            provenance_root=data.get("provenance_root", ""),
            remote=data.get("remote", ""),
            project=data.get("project", ""),
            worktree=data.get("worktree"),
            tool_version=read_legacy_tool_version(data),
            tree_manifest=tree_manifest,
        )
    except (OSError, json.JSONDecodeError, ValueError, KeyError):
        return None


def read_sidecar(path: Path) -> ProvenanceRecord | None:
    """Read a raw, unverified provenance record from a sidecar file or directory.

    If ``path`` is a directory, prefers ``PROVENANCE_FILENAME`` and falls back to
    legacy ``v0.1.x`` sidecar filenames if absent.
    """
    path = Path(path)
    if path.is_dir():
        for candidate in PROVENANCE_FILENAMES:
            cand_path = path / candidate
            if cand_path.exists():
                return read_state_record(cand_path)
        return None
    return read_state_record(path)
