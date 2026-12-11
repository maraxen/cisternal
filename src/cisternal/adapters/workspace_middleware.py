"""Standalone FastMCP v4 middleware for request-scoped workspace resolution."""

from __future__ import annotations

import asyncio
import contextlib
import warnings
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware.middleware import Middleware, MiddlewareContext
from mcp.shared.exceptions import MCPDeprecationWarning, MCPError, NoBackChannelError

from cisternal.workspace import (
    _normalize_explicit_path,
    parse_file_root_uri,
    workspace_root_source_var,
    workspace_root_var,
    workspace_roots_var,
)

_MODERN_PROTOCOL_VERSIONS: tuple[str, ...]
try:
    import mcp_types.version as _mcp_version

    _MODERN_PROTOCOL_VERSIONS = _mcp_version.MODERN_PROTOCOL_VERSIONS
except ImportError:
    _MODERN_PROTOCOL_VERSIONS = ()


def _is_file_scheme_uri(uri: Any) -> bool:
    if uri is None or isinstance(uri, (bytes, bytearray, memoryview)):
        return False
    try:
        return str(uri).strip().lower().startswith("file:")
    except Exception:
        return False


class WorkspaceContextMiddleware(Middleware):
    """Bind request-scoped workspace ContextVars for each MCP ``tools/call``.

    Install before ``CisternalMiddleware`` so workspace context is active
    around telemetry hooks, or pass ``workspace_context=True`` to
    ``CisternalMiddleware``.
    """

    def __init__(
        self,
        arg_names: tuple[str, ...] = ("project_root", "workspace_root"),
        use_mcp_roots: bool = True,
        roots_timeout_s: float = 0.5,
        require_unambiguous_root: bool = True,
        require_root_exists: bool = True,
    ) -> None:
        self._arg_names = tuple(arg_names)
        self._use_mcp_roots = use_mcp_roots
        self._roots_timeout_s = roots_timeout_s
        self._require_unambiguous_root = require_unambiguous_root
        self._require_root_exists = require_root_exists

    def _extract_explicit_arg(self, context: MiddlewareContext) -> Path | None:
        args = getattr(context.message, "arguments", None)
        if not isinstance(args, Mapping):
            return None
        for key in self._arg_names:
            if key in args:
                cand = _normalize_explicit_path(args.get(key), require_absolute=True)
                if cand is not None:
                    return cand
        return None

    async def _resolve_mcp_roots(
        self, context: MiddlewareContext
    ) -> tuple[Path | None, str, tuple[Path, ...]]:
        if not self._use_mcp_roots:
            return None, "roots_unavailable", ()

        fctx = getattr(context, "fastmcp_context", None)
        if fctx is None:
            return None, "roots_unavailable", ()

        try:
            session = fctx.session
        except RuntimeError:
            session = None
        if session is None:
            return None, "roots_unavailable", ()

        if (
            _MODERN_PROTOCOL_VERSIONS
            and getattr(session, "protocol_version", None) in _MODERN_PROTOCOL_VERSIONS
        ):
            return None, "roots_unavailable", ()

        if hasattr(session, "check_client_capability") and not session.check_client_capability(
            mt.ClientCapabilities(roots=mt.RootsCapability())
        ):
            return None, "roots_unavailable", ()

        try:
            # Keep warnings.catch_warnings() strictly around synchronous coroutine
            # creation so warnings.filters is never mutated across an await point.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", MCPDeprecationWarning)
                coro = session.list_roots()
            try:
                roots_result = await asyncio.wait_for(coro, timeout=self._roots_timeout_s)
            except BaseException:
                close = getattr(coro, "close", None)
                if callable(close):
                    close()
                raise
        except (NoBackChannelError, RuntimeError):
            return None, "roots_unavailable", ()
        except (TimeoutError, MCPError):
            return None, "roots_error", ()
        except Exception:
            return None, "roots_error", ()

        raw_roots = getattr(roots_result, "roots", None) or ()
        canon_roots: list[Path] = []
        seen: set[Path] = set()
        rejected_file_uri = False

        for root in raw_roots:
            uri = getattr(root, "uri", None)
            parsed = parse_file_root_uri(uri, resolve=False)
            if parsed is None:
                if _is_file_scheme_uri(uri):
                    rejected_file_uri = True
                continue
            try:
                canon = parsed.resolve()
            except (OSError, RuntimeError, ValueError):
                canon = parsed
            if canon not in seen:
                seen.add(canon)
                canon_roots.append(canon)

        if len(raw_roots) >= 2 and rejected_file_uri and len(canon_roots) >= 1:
            return None, "ambiguous_mcp_roots", tuple(canon_roots)

        if len(canon_roots) == 0:
            return None, "no_mcp_roots", ()

        if len(canon_roots) == 1:
            root_path = canon_roots[0]
            if self._require_root_exists and not root_path.is_dir():
                return None, "roots_unavailable", ()
            return root_path, "mcp_root", (root_path,)

        if self._require_unambiguous_root:
            return None, "ambiguous_mcp_roots", tuple(canon_roots)

        if self._require_root_exists:
            valid = tuple(p for p in canon_roots if p.is_dir())
            if not valid:
                return None, "roots_unavailable", ()
            return valid[0], "mcp_root", valid

        return canon_roots[0], "mcp_root", tuple(canon_roots)

    @contextlib.asynccontextmanager
    async def _workspace_scope(self, context: MiddlewareContext) -> AsyncIterator[None]:
        explicit = self._extract_explicit_arg(context)
        if explicit is None and workspace_root_source_var.get() is not None:
            yield
            return

        if explicit is not None:
            resolved_root: Path | None = explicit
            resolved_source = "explicit_arg"
            resolved_roots: tuple[Path, ...] = ()
        else:
            resolved_root, resolved_source, resolved_roots = await self._resolve_mcp_roots(context)

        if (
            resolved_root is None
            and workspace_root_var.get() is not None
            and workspace_root_source_var.get() is None
        ):
            yield
            return

        tok_root = workspace_root_var.set(resolved_root)
        tok_src = workspace_root_source_var.set(resolved_source)
        tok_roots = workspace_roots_var.set(resolved_roots)
        try:
            yield
        finally:
            with contextlib.suppress(ValueError):
                workspace_roots_var.reset(tok_roots)
            with contextlib.suppress(ValueError):
                workspace_root_source_var.reset(tok_src)
            with contextlib.suppress(ValueError):
                workspace_root_var.reset(tok_root)

    async def on_call_tool(self, context: MiddlewareContext, call_next: Any) -> Any:
        """Resolve workspace context for the duration of a single tool invocation."""
        async with self._workspace_scope(context):
            return await call_next(context)


__all__ = ["WorkspaceContextMiddleware"]
