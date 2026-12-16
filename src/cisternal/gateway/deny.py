"""Built-in deny list and risk classes for the gateway (FR-4).

The deny list is code, not config: a config entry cannot override it. No fastmcp import here.
"""

from __future__ import annotations

from fnmatch import fnmatchcase

# Exact myxcel tool names that must never be served (FR-4).
DENIED_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "reconnect",
        "mount_project",
        "umount_project",
        "remount_project",
        "push_project",
        "pull_project",
        "pull_path",
        "sync_project",
        "cancel_job",
        "forget_job",
        "register_job",
    }
)

# Glob patterns over the raw (un-prefixed) tool name (FR-4).
DENIED_TOOL_GLOBS: tuple[str, ...] = ("rsync_*", "warmify*", "snapshot_*")

# Phase 1 serves only these risk classes (FR-4).
ALLOWED_RISK_CLASSES: frozenset[str] = frozenset({"read", "cluster_read"})

# Every risk class the config may name. Anything outside this set is refused as unknown.
KNOWN_RISK_CLASSES: frozenset[str] = ALLOWED_RISK_CLASSES | {"write", "cluster_write"}


def denied_reason(tool_name: str) -> str | None:
    """Return why a raw tool name is on the built-in deny list, or None if it is not."""
    if tool_name in DENIED_TOOL_NAMES:
        return "deny-listed tool"
    for pattern in DENIED_TOOL_GLOBS:
        if fnmatchcase(tool_name, pattern):
            return f"deny-listed tool (matches {pattern})"
    return None
