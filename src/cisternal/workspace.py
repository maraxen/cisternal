"""Request-scoped MCP workspace root resolution (strictly stdlib-only).

This module provides filesystem workspace-root hints for MCP tools and dual
CLI+MCP helpers without importing ``fastmcp`` or ``pydantic``. It resolves
filesystem root candidates only, never logical project identity (slugs/IDs).
"""

from __future__ import annotations

import contextlib
import errno
import os
import urllib.parse
import urllib.request
from collections.abc import Iterator, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import Any

_SENTINEL_UNSET = frozenset({"", ".", "./", ".\\"})

workspace_root_var: ContextVar[Path | None] = ContextVar("cisternal.workspace_root", default=None)
workspace_root_source_var: ContextVar[str | None] = ContextVar(
    "cisternal.workspace_root_source", default=None
)
workspace_roots_var: ContextVar[tuple[Path, ...]] = ContextVar(
    "cisternal.workspace_roots", default=()
)


class AmbiguousWorkspaceRootError(ValueError):
    """Raised fail-closed when MCP client exposes multiple or mixed roots."""

    def __init__(self, roots: Sequence[Path], message: str | None = None) -> None:
        self.roots: tuple[Path, ...] = tuple(roots)
        if message is None:
            roots_desc = ", ".join(str(r) for r in self.roots) or "<mixed/non-local>"
            message = (
                "Ambiguous MCP workspace roots "
                f"({roots_desc}); pass an explicit project_root argument."
            )
        super().__init__(message)


def parse_file_root_uri(uri: Any, *, resolve: bool = False) -> Path | None:
    """Parse a local ``file://`` root URI into a normalized absolute ``Path``.

    Returns ``None`` on ``None``, ``bytes``, NUL bytes, non-``file`` schemes,
    non-local hosts (anything other than ``""`` or ``"localhost"``), query/
    fragment/params components, relative paths, or UNC-like ``//`` paths.
    Never raises.
    """
    if uri is None or isinstance(uri, (bytes, bytearray, memoryview)):
        return None
    try:
        raw_full = str(uri)
    except Exception:
        return None
    if "\x00" in raw_full:
        return None
    raw = raw_full.strip()
    if not raw:
        return None

    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return None

    if parsed.scheme.lower() != "file":
        return None
    if parsed.netloc.lower() not in ("", "localhost"):
        return None
    if parsed.params or parsed.query or parsed.fragment or not parsed.path:
        return None

    try:
        pathname = urllib.request.url2pathname(parsed.path)
    except ValueError:
        return None
    if not pathname or "\x00" in pathname or pathname.startswith("//"):
        return None

    cand = Path(pathname)
    if not cand.is_absolute():
        return None

    if resolve:
        try:
            return cand.resolve()
        except (OSError, RuntimeError, ValueError):
            return None
    return Path(os.path.normpath(os.fspath(cand)))


def _normalize_explicit_path(value: Any, *, require_absolute: bool = False) -> Path | None:
    """Normalize an explicit path argument or env var value.

    Treats ``None`` and empty/dot sentinels (``""``, ``"."``, ``"./"``,
    ``".\\"``, and ``Path("")``) as unset (``None``). Raises ``TypeError`` on
    non-pathlike values (including ``bool`` and ``bytes``) and ``ValueError``
    on embedded NUL bytes.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, os.PathLike)):
        raise TypeError(
            f"Workspace root must be str, os.PathLike, or None, got {type(value).__name__}"
        )

    raw = os.fspath(value)
    if isinstance(raw, bytes):
        raise TypeError("Workspace root path must be str, not bytes")
    if "\x00" in raw:
        raise ValueError("Workspace path contains NUL byte")

    cleaned = raw.strip()
    if cleaned in _SENTINEL_UNSET:
        return None

    cand = Path(cleaned).expanduser()
    if require_absolute and not cand.is_absolute():
        return None
    return cand


def _first_env_path(env_vars: Sequence[str]) -> Path | None:
    for var_name in env_vars:
        raw = os.environ.get(var_name)
        if raw is None:
            continue
        norm = _normalize_explicit_path(raw)
        if norm is not None:
            return norm
    return None


def resolve_workspace_root(
    explicit: str | os.PathLike[str] | None = None,
    *,
    pinned_env_vars: Sequence[str] = (),
    env_vars: Sequence[str] = (),
    fallback_cwd: bool = True,
    allow_mcp_cwd_fallback: bool = False,
    require_exists: bool = False,
    require_dir: bool = False,
) -> Path | None:
    """Resolve the active workspace root according to fail-closed precedence.

    Precedence order:
        1. ``explicit`` argument
        2. Request-scoped ``explicit_arg`` ContextVar
        3. ``pinned_env_vars`` (first non-sentinel env var)
        4. Request-scoped ``mcp_root`` ContextVar
        5. Fail-closed ``AmbiguousWorkspaceRootError`` if ``source == "ambiguous_mcp_roots"``
        6. ``env_vars`` (first non-sentinel env var)
        7. Unattributed ``workspace_root_var`` if ``source is None``
        8. ``Path.cwd()`` iff ``fallback_cwd`` is True and
           ``(source is None or allow_mcp_cwd_fallback)``
    """
    source = workspace_root_source_var.get()
    req_root = workspace_root_var.get()
    candidate: Path | None = None

    exp = _normalize_explicit_path(explicit)
    if exp is not None:
        candidate = exp
    elif source == "explicit_arg" and req_root is not None:
        candidate = req_root
    elif (pinned := _first_env_path(pinned_env_vars)) is not None:
        candidate = pinned
    elif source == "mcp_root" and req_root is not None:
        candidate = req_root
    elif source == "ambiguous_mcp_roots":
        raise AmbiguousWorkspaceRootError(workspace_roots_var.get())
    elif (env_path := _first_env_path(env_vars)) is not None:
        candidate = env_path
    elif source is None and req_root is not None:
        candidate = req_root
    elif fallback_cwd and (source is None or allow_mcp_cwd_fallback):
        candidate = Path.cwd()
    else:
        return None

    if require_exists or require_dir:
        if not candidate.exists():
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), os.fspath(candidate))
        if require_dir and not candidate.is_dir():
            raise NotADirectoryError(
                errno.ENOTDIR, os.strerror(errno.ENOTDIR), os.fspath(candidate)
            )

    return candidate


@contextlib.contextmanager
def workspace_root_context(
    path: str | os.PathLike[str] | None,
    *,
    source: str = "explicit_arg",
) -> Iterator[Path | None]:
    """Bind request-scoped workspace ContextVars for the duration of a ``with`` block."""
    resolved = _normalize_explicit_path(path)
    effective_source: str | None = (
        None if (resolved is None and source == "explicit_arg") else source
    )
    tok_root = workspace_root_var.set(resolved)
    tok_src = workspace_root_source_var.set(effective_source)
    tok_roots = workspace_roots_var.set(())
    try:
        yield resolved
    finally:
        with contextlib.suppress(ValueError):
            workspace_roots_var.reset(tok_roots)
        with contextlib.suppress(ValueError):
            workspace_root_source_var.reset(tok_src)
        with contextlib.suppress(ValueError):
            workspace_root_var.reset(tok_root)


__all__ = [
    "AmbiguousWorkspaceRootError",
    "parse_file_root_uri",
    "resolve_workspace_root",
    "workspace_root_context",
    "workspace_root_source_var",
    "workspace_root_var",
    "workspace_roots_var",
]
