"""The audit log: one JSONL line per tool call, and one per HTTP-layer refusal (FR-5).

A record is built from a fixed whitelist of fields (``build_record``). Nothing else from a request
can reach the file: no JWT, no ``Cf-Access-Jwt-Assertion``, no cookie, no header value. The
``client`` field is the self-reported User-Agent family, evidence only.

Path precedence, decided once per process: ``[audit] path`` in the config, then
``$XDG_STATE_HOME/cisternal-gateway/audit.jsonl`` (only when the variable is an absolute path),
then ``~/.local/state/cisternal-gateway/audit.jsonl``. ``resolve_audit_path`` returns the source
string with the path so the caller can log which layer decided.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OUTCOMES: frozenset[str] = frozenset({"ok", "tool_error", "refused", "child_failed"})
CLIENTS: tuple[str, ...] = ("claude", "gemini", "other")
RECORD_FIELDS: tuple[str, ...] = (
    "time",
    "email",
    "sub",
    "client",
    "tool",
    "outcome",
    "error",
    "duration_ms",
    "remote",
    "slurm_id",
)

_STATE_SUBDIR = "cisternal-gateway"
_FILE_NAME = "audit.jsonl"
_DIR_MODE = 0o700
_FILE_MODE = 0o600


def resolve_audit_path(
    configured: Path | None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> tuple[Path, str]:
    """Return ``(path, source)``, where source is ``config``, ``env`` or ``default``."""
    env = os.environ if env is None else env
    if configured is not None:
        return configured, "config"
    xdg = env.get("XDG_STATE_HOME", "")
    if xdg and Path(xdg).is_absolute():
        return Path(xdg) / _STATE_SUBDIR / _FILE_NAME, "env"
    base = (home or Path.home()) / ".local" / "state"
    return base / _STATE_SUBDIR / _FILE_NAME, "default"


def client_family(user_agent: str | None) -> str:
    """Map a User-Agent to ``claude``, ``gemini`` or ``other``. Self-reported; not a security test."""
    if not user_agent:
        return "other"
    lowered = user_agent.lower()
    if "claude" in lowered:
        return "claude"
    if "gemini" in lowered:
        return "gemini"
    return "other"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def build_record(
    *,
    outcome: str,
    tool: str | None,
    email: str | None,
    sub: str | None,
    client: str,
    duration_ms: float,
    remote: str | None,
    slurm_id: str | None,
    error: str | None,
    time: str | None = None,
) -> dict[str, Any]:
    """The only constructor of an audit record. Raises ``ValueError`` for an unknown outcome."""
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown audit outcome {outcome!r}")
    return {
        "time": time or utc_now_iso(),
        "email": email,
        "sub": sub,
        "client": client,
        "tool": tool,
        "outcome": outcome,
        "error": error,
        "duration_ms": round(duration_ms, 3),
        "remote": remote,
        "slurm_id": slurm_id,
    }


class AuditLog:
    """Append-only JSONL writer. Each record is one ``os.write`` under a lock, so lines never mix."""

    def __init__(self, path: Path, *, source: str = "config") -> None:
        self.path = Path(path)
        self.source = source
        self._lock = threading.Lock()

    def write(self, record: Mapping[str, Any]) -> None:
        line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
        with self._lock:
            self._ensure_dir()
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, _FILE_MODE)
            try:
                # The mode argument is masked by umask and ignored for an existing file.
                os.fchmod(fd, _FILE_MODE)
                view = memoryview(line)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
            finally:
                os.close(fd)

    def _ensure_dir(self) -> None:
        parent = self.path.parent
        if parent.is_dir():
            return
        # mkdir's mode is masked by umask, so set it again on the directory this call created.
        parent.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        os.chmod(parent, _DIR_MODE)
