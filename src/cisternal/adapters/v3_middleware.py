"""CisternalMiddleware: FastMCP v3 integration via middleware hook (spec §3.7).

Middleware fires on_call_tool for each tool call, wrapping the tool execution
with telemetry: emit_start, measure duration, emit_end or emit_error, return
shaped envelope. By default (``reraise=False``, back-compat), never re-raises
exceptions to the transport (CH-5) -- the adapter's shape_error is used to
build a returned error envelope instead.

Bugfix (cisternal/mcp-middleware-fix, 260728): against a *real* FastMCP
server, ``call_next(context)`` returns a ``fastmcp.tools.tool.ToolResult``,
never a ``dict`` -- FastMCP's own mixins later call ``.to_mcp_result()`` on
whatever this middleware returns. The previous hardcoded
``BathosAdapter()`` -- whose ``shape_ok`` checks ``isinstance(result, dict)``
-- silently discarded every real tool result, and its ``shape_error`` returns
a plain dict that has no ``.to_mcp_result()``, crashing with AttributeError
on every tool error. Fixed by:
  (1) an injectable ``adapter`` constructor param (defaults to
      ``BathosAdapter()`` for back-compat with existing v2/contemplex-style
      consumers who want a shaped dict envelope);
  (2) a ``reraise`` constructor flag: when True, telemetry (span timing,
      exception type/message) is still recorded on error, but the original
      exception is then re-raised untouched rather than shaped, letting
      FastMCP's own error mapping run exactly as if no middleware were
      installed. Pair this with ``adapters.base.PassthroughAdapter`` (whose
      ``shape_ok`` returns the ``ToolResult`` completely unmodified) for a
      real FastMCP server -- see that class's docstring.

(CH-10, AC-MCP-4) Token management: set/reset with ValueError guard for
cross-context token resets (possible in asyncio context copy scenarios).
"""

from collections.abc import Mapping
import inspect
import os
import time
import uuid
from typing import Any

from fastmcp.server.middleware.middleware import Middleware, MiddlewareContext
from cisternal.telemetry.codepath import compute_arg_shape, emit_tool_shape
from cisternal.telemetry.context import (
    _last_recovery_var,
    mcp_request_id_var,
    session_id_var,
)
from cisternal.adapters.base import AdapterBase, DictEnvelopeAdapter
from cisternal.adapters.workspace_middleware import WorkspaceContextMiddleware
from cisternal.workspace import workspace_root_var


def _session_id_from_meta(meta: Any) -> str | None:
    """Extract a non-empty string ``sessionId`` from an MCP ``_meta`` payload."""
    if meta is None:
        return None
    if isinstance(meta, Mapping):
        raw = meta.get("sessionId")
        if isinstance(raw, str):
            return raw.strip() or None
    extra = getattr(meta, "model_extra", None)
    if isinstance(extra, Mapping):
        raw = extra.get("sessionId")
        if isinstance(raw, str):
            return raw.strip() or None
    raw = getattr(meta, "sessionId", None)
    if isinstance(raw, str):
        return raw.strip() or None
    return None


def _resolve_session_id(context: MiddlewareContext) -> str | None:
    """Resolve session_id: _meta.sessionId -> CISTERNAL_SESSION_ID -> None."""
    msg = getattr(context, "message", None)
    if msg is not None:
        for attr in ("meta", "_meta"):
            sid = _session_id_from_meta(getattr(msg, attr, None))
            if sid is not None:
                return sid

    fctx = getattr(context, "fastmcp_context", None)
    if fctx is not None:
        try:
            req_ctx = getattr(fctx, "request_context", None)
        except Exception:
            req_ctx = None
        if req_ctx is not None:
            for attr in ("meta", "_meta"):
                sid = _session_id_from_meta(getattr(req_ctx, attr, None))
                if sid is not None:
                    return sid

    return os.environ.get("CISTERNAL_SESSION_ID", "").strip() or None


def _resolve_cwd() -> str:
    """Resolve active workspace root when bound, defaulting to os.getcwd()."""
    ws_root = workspace_root_var.get()
    if ws_root is not None:
        return str(ws_root)
    return os.getcwd()


def _call_emit_start(
    adapter: AdapterBase,
    tool_name: str,
    arg_keys: list[str],
    request_id: str,
    arg_shape: dict[str, Any],
) -> None:
    """Pass arg_shape to adapter.emit_start when its signature accepts it."""
    try:
        sig = inspect.signature(adapter.emit_start)
    except (TypeError, ValueError):
        sig = None
    if sig is not None:
        supports_arg_shape = "arg_shape" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if not supports_arg_shape:
            adapter.emit_start(tool_name, arg_keys, request_id)
            return
    adapter.emit_start(tool_name, arg_keys, request_id, arg_shape=arg_shape)


class _NullAsyncContext:
    """Zero-allocation async context manager for ``workspace_context=False``."""

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: object) -> None:
        return None


_NULL_ASYNC_CM = _NullAsyncContext()


class CisternalMiddleware(Middleware):
    """Middleware for FastMCP v3 servers.

    Wires via: server.add_middleware(CisternalMiddleware()).
    Fires on every tools/call request (spec §3.7).

    Args:
        adapter: Consumer-specific AdapterBase implementation that owns
            telemetry event-name validation and response shaping. Defaults
            to ``BathosAdapter()`` for back-compat. Pass
            ``adapters.base.PassthroughAdapter()`` when installing against a
            real FastMCP server, so successful ``ToolResult`` values are
            returned unmodified instead of being reshaped into a dict
            envelope.
        reraise: If True, a tool-call exception is still fully recorded via
            ``adapter.emit_error`` but is then re-raised as-is (bare
            ``raise``) instead of being passed to ``adapter.shape_error``.
            This lets FastMCP's own NotFoundError/ValidationError/ToolError
            handling run unmodified, as if this middleware weren't
            installed. Defaults to False (original CH-5 behavior: never
            re-raise, always return a shaped error envelope).
        workspace_context: Keyword-only flag. When True, delegates workspace
            resolution to an internal ``WorkspaceContextMiddleware`` before
            ``emit_start`` and ``t0`` so ``duration_ms`` excludes ``roots/list``
            RPC latency. Defaults to False (zero change to Mock/existing paths).
    """

    def __init__(
        self,
        adapter: AdapterBase | None = None,
        reraise: bool = False,
        *,
        workspace_context: bool = False,
    ) -> None:
        self._adapter = adapter or DictEnvelopeAdapter()
        self._reraise = reraise
        self._workspace_middleware: WorkspaceContextMiddleware | None = (
            WorkspaceContextMiddleware() if workspace_context else None
        )

    async def on_call_tool(self, context: MiddlewareContext, call_next: Any) -> Any:
        """Intercept tool call, emit telemetry, and return shaped response.

        Args:
            context: MiddlewareContext with .message = CallToolRequestParams.
                    .message.name = tool name (str)
                    .message.arguments = tool arguments (dict|None)
            call_next: Async callable to invoke the actual tool.

        Returns:
            ``self._adapter.shape_ok(tool_name, result)`` on success -- for
            ``PassthroughAdapter`` this is the ``ToolResult`` unmodified.
            On error: if ``reraise`` is False (default), the shaped error
            envelope from ``self._adapter.shape_error`` (never raises -- CH-5).
            If ``reraise`` is True, the original exception is re-raised after
            telemetry is recorded.
        """
        scope = (
            self._workspace_middleware._workspace_scope(context)
            if self._workspace_middleware is not None
            else _NULL_ASYNC_CM
        )
        async with scope:
            tool_name = context.message.name
            arguments = context.message.arguments or {}
            arg_keys = sorted(arguments.keys())  # CH-6: client-supplied keys only
            arg_shape = compute_arg_shape(arguments)
            request_id = uuid.uuid4().hex
            session_id = _resolve_session_id(context)

            cwd = _resolve_cwd()

            # Set mcp_request_id and session_id in context for this call
            token = mcp_request_id_var.set(request_id)
            session_token = session_id_var.set(session_id)
            adapter = self._adapter
            try:
                # emit_start runs before the inner try/except below, so it could break
                # the tool call before it even starts -- safe because
                # AdapterBase.emit_start guards its own emit_event() call.
                _call_emit_start(adapter, tool_name, arg_keys, request_id, arg_shape)
                emit_tool_shape(tool_name, arg_shape, request_id, cwd=cwd)
                t0 = time.monotonic_ns()

                try:
                    result = await call_next(context)
                    adapter.emit_end(
                        tool_name, request_id, (time.monotonic_ns() - t0) / 1e6
                    )
                    return adapter.shape_ok(tool_name, result)
                except Exception as exc:
                    adapter.emit_error(tool_name, request_id, exc)
                    if self._reraise:
                        raise
                    return adapter.shape_error(tool_name, exc)
                finally:
                    # Recovery-telemetry bridge (companion spec, Spec B AC2-AC4): the
                    # `finally` block is the only placement that runs uniformly across
                    # success, a shaped error, and (under this middleware's
                    # `reraise=True` config) a re-raised exception past the dead
                    # `except` branch above. If a recovery attempt happened inside the
                    # composed callable invoked via call_next (Spec A's mechanism),
                    # the contextvar carries its outcome here.
                    recovery_payload = _last_recovery_var.get()
                    if recovery_payload is not None:
                        synthetic_name = f"recovery:{recovery_payload['tool']}"
                        adapter.emit_start(synthetic_name, arg_keys, request_id)
                        if recovery_payload["outcome"] == "recovered":
                            adapter.emit_end(
                                synthetic_name,
                                request_id,
                                recovery_payload["duration_ms"],
                            )
                        else:
                            adapter.emit_error(
                                synthetic_name, request_id, recovery_payload["exc"]
                            )
                        # AC3: plain overwrite, not the token-based .reset() pattern —
                        # the .set() above happened in a different call frame (inside
                        # the composed callable), so no token is available here.
                        _last_recovery_var.set(None)
            finally:
                try:
                    session_id_var.reset(session_token)
                except ValueError:
                    # AC-MCP-4: Token was created in a different Context. Swallow and continue.
                    pass
                try:
                    mcp_request_id_var.reset(token)
                except ValueError:
                    # AC-MCP-4: Token was created in a different Context (e.g., via
                    # copy_context().run() in asyncio). Swallow and continue.
                    pass
