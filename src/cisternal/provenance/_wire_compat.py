"""Sunset-dated v0.1.x provenance wire-compatibility constants and helpers.

Sunset: remove in cisternal v0.2.0 (ecosystem spec 261211 §4.1 #8, OD-6(a)).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

LEGACY_PROVENANCE_FILENAME = ".myxcel_provenance.json"
LEGACY_ENV_CHANNEL_SOURCE = "myxcel-env"
LEGACY_SIDECAR_CHANNEL_SOURCE = "myxcel-sidecar"
LEGACY_STATE_NAMESPACE = "myxcel"
LEGACY_TOOL_VERSION_FIELD = "myxcel_version"

LEGACY_ENV_KEYS: dict[str, str] = {
    "schema_version": "MYXCEL_PROVENANCE_SCHEMA",
    "provenance_status": "MYXCEL_PROVENANCE_STATUS",
    "git_sha": "MYXCEL_GIT_SHA",
    "git_branch": "MYXCEL_GIT_BRANCH",
    "git_dirty": "MYXCEL_GIT_DIRTY",
    "dirty_content_id": "MYXCEL_GIT_DIRTY_CONTENT_ID",
    "capture_stage": "MYXCEL_PROVENANCE_STAGE",
    "sync_state": "MYXCEL_PROVENANCE_SYNC_STATE",
    "computed_at": "MYXCEL_PROVENANCE_COMPUTED_AT",
    "provenance_root": "MYXCEL_PROVENANCE_ROOT",
    "provenance_file": "MYXCEL_PROVENANCE_FILE",
}


def build_legacy_env(
    *,
    schema_version: str,
    provenance_status: str,
    git_sha: str,
    git_branch: str,
    git_dirty: str,
    dirty_content_id: str,
    capture_stage: str,
    sync_state: str,
    computed_at: str,
    provenance_root: str,
    provenance_file: str,
) -> dict[str, str]:
    """Build legacy MYXCEL_* wire-compat env dict for v0.1.x cluster jobs."""
    return {
        LEGACY_ENV_KEYS["schema_version"]: schema_version,
        LEGACY_ENV_KEYS["provenance_status"]: provenance_status,
        LEGACY_ENV_KEYS["git_sha"]: git_sha,
        LEGACY_ENV_KEYS["git_branch"]: git_branch,
        LEGACY_ENV_KEYS["git_dirty"]: git_dirty,
        LEGACY_ENV_KEYS["dirty_content_id"]: dirty_content_id,
        LEGACY_ENV_KEYS["capture_stage"]: capture_stage,
        LEGACY_ENV_KEYS["sync_state"]: sync_state,
        LEGACY_ENV_KEYS["computed_at"]: computed_at,
        LEGACY_ENV_KEYS["provenance_root"]: provenance_root,
        LEGACY_ENV_KEYS["provenance_file"]: provenance_file,
    }


def extract_legacy_env_raw(src: Mapping[str, str]) -> dict[str, str] | None:
    """Extract normalized provenance env fields from legacy MYXCEL_* variables."""
    schema_key = LEGACY_ENV_KEYS["schema_version"]
    if schema_key not in src:
        return None
    return {
        "schema_version": src.get(schema_key, ""),
        "provenance_status": src.get(LEGACY_ENV_KEYS["provenance_status"], ""),
        "git_sha": src.get(LEGACY_ENV_KEYS["git_sha"], ""),
        "git_branch": src.get(LEGACY_ENV_KEYS["git_branch"], ""),
        "git_dirty": src.get(LEGACY_ENV_KEYS["git_dirty"], ""),
        "dirty_content_id": src.get(LEGACY_ENV_KEYS["dirty_content_id"], ""),
        "capture_stage": src.get(LEGACY_ENV_KEYS["capture_stage"], "push"),
        "sync_state": src.get(LEGACY_ENV_KEYS["sync_state"], "unverified"),
        "computed_at": src.get(LEGACY_ENV_KEYS["computed_at"], ""),
        "provenance_root": src.get(LEGACY_ENV_KEYS["provenance_root"], ""),
    }


def read_legacy_tool_version(data: Mapping[str, Any]) -> str:
    """Read tool_version or legacy myxcel_version from a decoded sidecar dict."""
    val = data.get("tool_version")
    if val:
        return str(val)
    legacy = data.get(LEGACY_TOOL_VERSION_FIELD)
    return str(legacy) if legacy else ""


def pop_legacy_tool_version(kwargs: dict[str, Any]) -> str | None:
    """Extract legacy tool-version keyword argument if supplied by a v0.1.x caller."""
    if LEGACY_TOOL_VERSION_FIELD in kwargs:
        val = kwargs.pop(LEGACY_TOOL_VERSION_FIELD)
        return str(val) if val is not None else ""
    return None
