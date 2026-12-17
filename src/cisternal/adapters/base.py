"""AdapterBase: Consumer-agnostic adapter protocol (spec §3.6, §5.4).

Each adapter owns the event-name set (ALLOWED_NAMES) and the response shape
for its consumer (shape_ok/shape_error). The MCP wrappers (CisternalMiddleware,
traced_tool) instantiate an adapter, delegate telemetry emission + shaping to it,
and never re-raise exceptions (CH-5).

(CH-9) Runtime name guard: emit_start/end/error check that the emitted name is
in self.ALLOWED_NAMES; on mismatch, calls _swallow_name_error (stderr warn + continue).
Tests monkeypatch _swallow_name_error to raise AssertionError instead.

emit_start/end/error guard their emit_event() call with a local try/except
(stderr warn + continue) so a telemetry failure can never break the caller
(all v2/v3 wrapper call sites can call these unguarded and still uphold
CH-5) -- defense in depth on top of emit_event's own never-raise contract.
This guard deliberately wraps only the emit_event() call, not the
ALLOWED_NAMES check/_swallow_name_error() above it, so the AC-NAMEFREEZE-4
test escape hatch (monkeypatching _swallow_name_error to raise) still
propagates normally.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
import logging
import json
import re
import sys
from typing import Any

from cisternal import emit_event


# ---------------------------------------------------------------------------
# Defense-in-depth telemetry redaction (security review, 260805
# nlm-adapter-recovery-telemetry-bridge spec).
#
# emit_error() forwards str(exc) into whatever telemetry sink is configured
# (JSONL file, and optionally OTLP network egress via
# CISTERNAL_OTLP_ENDPOINT -- see telemetry/otlp_exporter.py). No confirmed
# live secret leak exists today, but at least one consumer wrapping a
# Google-auth-backed client embeds live session identifiers directly in
# request URLs (``f.sid=<value>``) and cookie-shaped auth tokens. A future
# exception type (in that consumer, or any other cisternal consumer) letting
# one of those raw values escape into str(exc) would otherwise be silently
# persisted/exported with nothing to catch it. This scrub runs once, here,
# so it applies uniformly regardless of which exporter is configured.
#
# Deliberately narrow: named, secret-shaped patterns only -- no generic
# high-entropy-token catch-all -- to avoid mangling ordinary error messages
# for cisternal's OTHER consumers (myxcel, xperiri, contemplex, bathos),
# whose exceptions have nothing to do with Google auth. A message with none
# of these patterns must pass through byte-identical.
# ---------------------------------------------------------------------------

_REDACTED = "[REDACTED]"

# Known Google auth cookie names (matches the consumer's own
# ESSENTIAL_COOKIES convention in notebooklm_tools/mcp/tools/_utils.py).
# Matched case-sensitively -- these are canonically upper/mixed-case; a
# case-insensitive match here would widen the blast radius for no benefit.
_GOOGLE_AUTH_COOKIE_NAMES = (
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PSIDCC",
    "__Secure-3PSIDCC",
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "__Secure-OSID",
    "__Secure-1PSID",
    "__Secure-3PSID",
    "SAPISID",
    "APISID",
    "SIDCC",
    "HSID",
    "SSID",
    "OSID",
    "SID",
)

# Order within the alternation doesn't need to be longest-first: each
# alternative is anchored on a leading \b and a trailing literal "=", so
# e.g. "HSID=" can't spuriously match the "SID" alternative (no \b between
# H and S) and "SIDCC=" backtracks past the "SID" alternative (no "=" right
# after "SID") to match "SIDCC" instead.
_COOKIE_NAME_VALUE_RE = re.compile(
    r"\b("
    + "|".join(re.escape(n) for n in _GOOGLE_AUTH_COOKIE_NAMES)
    + r")=([^;,\s\"']+)"
)

# `f.sid=<value>` / `sid=<value>` query-string session params (case-insensitive
# per the consumer's own URL construction, which lowercases these keys).
_SID_PARAM_RE = re.compile(r"\b(f\.sid|sid)=([^&\s\"'<>]+)", re.IGNORECASE)

# `Cookie: <...>` header values. Requires an "=" somewhere on the rest of
# the line so an unrelated message like "Cookie: header missing" (no "=")
# passes through unchanged rather than being over-redacted.
_COOKIE_HEADER_RE = re.compile(r"(?i)\bCookie:\s*(?=[^\r\n]*=)[^\r\n]+")

# `Authorization: Bearer <token>` -- redact the whole header value.
_AUTHORIZATION_BEARER_RE = re.compile(r"(?i)\bAuthorization:\s*Bearer\s+\S+")

# Bare `Bearer <token>` without an "Authorization:" prefix.
_BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")


def _redact_secrets(text: str) -> str:
    """Scrub known secret-shaped substrings from *text* (defense in depth).

    Covers: Authorization/Bearer tokens, Cookie header values, named Google
    auth cookie NAME=value pairs, and sid/f.sid URL query params. Leaves
    the rest of the message intact for debuggability -- only the matched
    secret material is replaced with ``[REDACTED]``.

    A message containing none of these patterns is returned unchanged
    (byte-identical), by construction: each regex only fires on an actual
    pattern match, so no substitution occurs when nothing matches.

    Args:
        text: The candidate string (typically ``str(exc)``).

    Returns:
        The scrubbed string, safe to hand to a telemetry exporter.
    """
    if not text:
        return text
    redacted = _AUTHORIZATION_BEARER_RE.sub(f"Authorization: {_REDACTED}", text)
    redacted = _BEARER_RE.sub(_REDACTED, redacted)
    redacted = _COOKIE_HEADER_RE.sub(f"Cookie: {_REDACTED}", redacted)
    redacted = _COOKIE_NAME_VALUE_RE.sub(
        lambda m: f"{m.group(1)}={_REDACTED}", redacted
    )
    redacted = _SID_PARAM_RE.sub(lambda m: f"{m.group(1)}={_REDACTED}", redacted)
    return redacted


@dataclass(frozen=True, slots=True)
class NormalizedError:
    """Normalized error representation for adapter results and exceptions (spec §Pre-1).

    Pure data container. Never writes to disk or emits telemetry directly.
    """

    is_error: bool
    error_code: str
    error_message: str
    resolution_hint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert normalized error to dictionary envelope.

        Returns:
            Dict containing 'ok' (bool), 'error_code' (str), 'message' (str),
            and 'resolution_hint' (str | None).
        """
        return {
            "ok": not self.is_error,
            "error_code": self.error_code,
            "message": self.error_message,
            "resolution_hint": self.resolution_hint,
        }

    def __getitem__(self, item: str) -> Any:
        return self.to_dict()[item]

    def get(self, item: str, default: Any = None) -> Any:
        return self.to_dict().get(item, default)

    def __contains__(self, item: str) -> bool:
        return item in self.to_dict()


class AdapterBase(ABC):
    """Abstract base for MCP tool adapters (v3 middleware, v2 decorator, etc.).

    Each subclass defines:
    - ALLOWED_NAMES: frozenset[str] of event names this adapter may emit.
    - shape_ok(tool_name, result): Transform success response.
    - shape_error(tool_name, exc): Transform error response.
    """

    ALLOWED_NAMES: frozenset[str]

    def _safe_emit_event(self, name: str, **fields: Any) -> None:
        """Call emit_event(), guarding against it ever breaking the caller.

        emit_event() is documented never-raise; this is defense in depth in
        case that leaf contract is ever violated. Never call this to guard
        _swallow_name_error -- callers must check ALLOWED_NAMES and invoke
        _swallow_name_error() before calling this (see AC-NAMEFREEZE-4).
        """
        try:
            emit_event(name, **fields)
        except Exception as e:
            print(f"[cisternal] {name} emission failed: {e}", file=sys.stderr)

    def emit_start(
        self,
        tool_name: str,
        arg_keys: list[str],
        request_id: str,
        *,
        arg_shape: dict[str, Any] | None = None,
    ) -> None:
        """Emit mcp.call_start event.

        Args:
            tool_name: Name of the tool being called.
            arg_keys: Sorted list of argument keys (spec §3.7, §3.8).
            request_id: Unique request ID for this invocation.
            arg_shape: Optional closed-domain argument-shape summary (FR-5).
        """
        name = "mcp.call_start"
        if name not in self.ALLOWED_NAMES:
            self._swallow_name_error(name)
        fields: dict[str, Any] = {
            "tool": tool_name,
            "arg_keys": arg_keys,
            "request_id": request_id,
        }
        if arg_shape is not None:
            fields["arg_shape"] = arg_shape
        self._safe_emit_event(name, **fields)

    def emit_end(self, tool_name: str, request_id: str, duration_ms: float) -> None:
        """Emit mcp.call_end event.

        Args:
            tool_name: Name of the tool that executed.
            request_id: The request ID from emit_start.
            duration_ms: Duration of execution in milliseconds.
        """
        name = "mcp.call_end"
        if name not in self.ALLOWED_NAMES:
            self._swallow_name_error(name)
        self._safe_emit_event(
            name, tool=tool_name, request_id=request_id, duration_ms=duration_ms
        )

    def emit_error(self, tool_name: str, request_id: str, exc: BaseException) -> None:
        """Emit mcp.tool_error event.

        ``exc_msg`` is passed through ``_redact_secrets`` before it reaches
        ``emit_event`` (and therefore any configured exporter -- JSONL and/or
        OTLP network egress) -- defense in depth against a future exception
        type letting a live secret (session id, auth cookie, bearer token)
        escape into ``str(exc)``. See module docstring above
        ``_redact_secrets`` for the full rationale.

        Args:
            tool_name: Name of the tool that raised.
            request_id: The request ID from emit_start.
            exc: The exception that was raised.
        """
        name = "mcp.tool_error"
        if name not in self.ALLOWED_NAMES:
            self._swallow_name_error(name)
        self._safe_emit_event(
            name,
            tool=tool_name,
            request_id=request_id,
            exc_type=type(exc).__name__,
            exc_msg=_redact_secrets(str(exc)),
            level=logging.ERROR,
        )

    @abstractmethod
    def shape_ok(self, tool_name: str, result: Any) -> Any:
        """Shape a successful tool result for the consumer.

        Args:
            tool_name: Name of the tool (for context).
            result: The result returned by the tool.

        Returns:
            Consumer-specific shaped response (dict, str, or other).
        """
        pass

    @abstractmethod
    def shape_error(self, tool_name: str, exc: BaseException, **fields: Any) -> Any:
        """Shape an error response for the consumer (never re-raises).

        Args:
            tool_name: Name of the tool (for context).
            exc: The exception that was caught.
            **fields: Optional extra fields for the error envelope.

        Returns:
            Consumer-specific error shape (dict, str, or other).
        """
        pass

    def _swallow_name_error(self, name: str) -> None:
        """Handle illegal event name: log to stderr and return (warn-and-continue).

        Tests may monkeypatch this to raise AssertionError (AC-NAMEFREEZE-4).

        Args:
            name: The illegal event name.
        """
        print(f"[cisternal] ILLEGAL event name: {name!r}", file=sys.stderr)

    def normalize_error(self, raw_err: Any) -> NormalizedError:
        """Normalize raw adapter error or result into NormalizedError (spec §Pre-1).

        Default non-abstract implementation examining dict structure:
        - Checks for `ok is False`, `is_error is True`, or present `error_code`.
        - Pure function: zero file I/O.

        Args:
            raw_err: Any raw return value or error dict from tool execution.

        Returns:
            NormalizedError instance.
        """
        if isinstance(raw_err, NormalizedError):
            return raw_err
        if isinstance(raw_err, BaseException):
            return self.normalize_exception(raw_err)

        if isinstance(raw_err, dict):
            ok_val = raw_err.get("ok")
            is_err_val = raw_err.get("is_error")
            code_val = raw_err.get("error_code") or raw_err.get("code")

            if (
                ok_val is False
                or is_err_val is True
                or (bool(code_val) and ok_val is not True)
            ):
                code_str = getattr(code_val, "name", None) or str(
                    code_val or "UNKNOWN_ERROR"
                )
                error_message = str(
                    raw_err.get("error_message")
                    or raw_err.get("message")
                    or raw_err.get("error")
                    or ""
                )
                resolution_hint = (
                    raw_err.get("resolution_hint") or raw_err.get("hint") or None
                )
                return NormalizedError(
                    is_error=True,
                    error_code=code_str,
                    error_message=error_message,
                    resolution_hint=resolution_hint,
                )

        return NormalizedError(
            is_error=False,
            error_code="",
            error_message="",
            resolution_hint=None,
        )

    def normalize_exception(self, exc: BaseException) -> NormalizedError:
        """Normalize raised exception into NormalizedError (spec §Pre-1).

        Default non-abstract implementation extracting exception type and scrubbed message.
        Pure function: zero file I/O.

        Args:
            exc: The caught exception.

        Returns:
            NormalizedError instance with is_error=True.
        """
        return NormalizedError(
            is_error=True,
            error_code=type(exc).__name__,
            error_message=_redact_secrets(str(exc)),
            resolution_hint=None,
        )


class DictEnvelopeAdapter(AdapterBase):
    """Adapter for v3 middleware expecting dict envelopes.

    Event names (spec §4.2): mcp.call_start, mcp.call_end, mcp.tool_error.
    Response shape: dict envelope with ok/error_code/error/resolution_hint.
    """

    ALLOWED_NAMES = frozenset({"mcp.call_start", "mcp.call_end", "mcp.tool_error"})

    def shape_ok(self, tool_name: str, result: Any) -> Any:
        """Shape success: merge dict results, add envelope fields.

        If result is a dict, spread it and add envelope.
        Otherwise, return minimal envelope.
        """
        if isinstance(result, dict):
            return {
                **result,
                "ok": True,
                "error_code": None,
                "error": None,
                "resolution_hint": None,
            }
        return {
            "ok": True,
            "error_code": None,
            "error": None,
            "resolution_hint": None,
        }

    def shape_error(self, tool_name: str, exc: BaseException, **fields: Any) -> Any:
        """Shape error: error envelope with error_code and message."""
        return {
            "ok": False,
            "error_code": "INTERNAL",
            "error": str(exc),
            "resolution_hint": "",
        }

    def normalize_error(self, raw_err: Any) -> NormalizedError:
        """Normalize dict error envelope (reads ok, error_code, error, resolution_hint)."""
        if isinstance(raw_err, NormalizedError):
            return raw_err
        if isinstance(raw_err, BaseException):
            return self.normalize_exception(raw_err)

        if isinstance(raw_err, dict):
            ok_val = raw_err.get("ok")
            if ok_val is False:
                code_val = raw_err.get("error_code")
                code = getattr(code_val, "name", None) or str(code_val or "INTERNAL")
                msg = str(raw_err.get("error") or raw_err.get("message") or "")
                hint = raw_err.get("resolution_hint") or None
                return NormalizedError(
                    is_error=True,
                    error_code=code,
                    error_message=msg,
                    resolution_hint=hint,
                )
            if ok_val is True:
                return NormalizedError(
                    is_error=False,
                    error_code="",
                    error_message="",
                    resolution_hint=None,
                )
            if raw_err.get("error_code"):
                code_val = raw_err["error_code"]
                code = getattr(code_val, "name", None) or str(code_val)
                msg = str(raw_err.get("error") or raw_err.get("message") or "")
                hint = raw_err.get("resolution_hint") or None
                return NormalizedError(
                    is_error=True,
                    error_code=code,
                    error_message=msg,
                    resolution_hint=hint,
                )
            if bool(raw_err.get("error")) and isinstance(raw_err.get("error"), str):
                hint = raw_err.get("resolution_hint") or None
                return NormalizedError(
                    is_error=True,
                    error_code="INTERNAL",
                    error_message=str(raw_err["error"]),
                    resolution_hint=hint,
                )
        return super().normalize_error(raw_err)


class PassthroughAdapter(AdapterBase):
    """Adapter for a real FastMCP v3 server (bugfix, cisternal/mcp-middleware-fix).

    Event names (spec §4.2): mcp.call_start, mcp.call_end, mcp.tool_error.
    Response shape: pure passthrough. ``shape_ok`` returns whatever
    ``call_next`` produced completely unmodified -- critical against a real
    FastMCP server, where that value is a ``fastmcp.tools.tool.ToolResult``
    (never a ``dict``). Reshaping or discarding it -- as ``DictEnvelopeAdapter``'s
    ``isinstance(result, dict)`` check does -- silently breaks every real
    tool call, since FastMCP's own mixins call ``.to_mcp_result()`` on
    whatever this adapter returns.

    Intended to be paired with ``CisternalMiddleware(reraise=True)``, so
    ``shape_error`` is never exercised in practice: the middleware re-raises
    the original exception itself before consulting the adapter. If used
    with ``reraise=False``, ``shape_error`` re-raises the original exception
    rather than trying to fabricate a dict-shaped error envelope that real
    FastMCP consumers wouldn't recognize as a ``ToolResult``.
    """

    ALLOWED_NAMES = frozenset({"mcp.call_start", "mcp.call_end", "mcp.tool_error"})

    def shape_ok(self, tool_name: str, result: Any) -> Any:
        """Shape success: passthrough, unmodified -- see class docstring."""
        return result

    def shape_error(self, tool_name: str, exc: BaseException, **fields: Any) -> Any:
        """Shape error: re-raise the original exception (no dict shape exists
        for a real FastMCP ``ToolResult`` error). Prefer
        ``CisternalMiddleware(reraise=True)``, which never calls this."""
        raise exc

    def normalize_error(self, raw_err: Any) -> NormalizedError:
        """Normalize FastMCP or passthrough tool result without re-raising."""
        if isinstance(raw_err, NormalizedError):
            return raw_err
        if isinstance(raw_err, BaseException):
            return self.normalize_exception(raw_err)

        if getattr(raw_err, "is_error", None) is True:
            return NormalizedError(
                is_error=True,
                error_code="TOOL_ERROR",
                error_message=str(getattr(raw_err, "content", "") or raw_err),
                resolution_hint=None,
            )

        return super().normalize_error(raw_err)


class PassthroughEnvelopeAdapter(AdapterBase):
    """Adapter for sync v2 decorators returning native objects or dict error envelopes.

    Event names (spec §4.2): mcp.call_start, mcp.call_end, mcp.tool_error.
    Response shape: passthrough for success; structured ``ok=False`` dict for error.
    """

    ALLOWED_NAMES = frozenset({"mcp.call_start", "mcp.call_end", "mcp.tool_error"})

    def shape_ok(self, tool_name: str, result: Any) -> Any:
        """Shape success: passthrough result unchanged."""
        return result

    def shape_error(self, tool_name: str, exc: BaseException, **fields: Any) -> Any:
        """Shape error: standard structured error envelope."""
        return {
            "ok": False,
            "error_code": "INTERNAL",
            "error": f"{type(exc).__name__}: {exc}",
        }

    def normalize_error(self, raw_err: Any) -> NormalizedError:
        """Normalize structured response or error envelope."""
        if isinstance(raw_err, NormalizedError):
            return raw_err
        if isinstance(raw_err, BaseException):
            return self.normalize_exception(raw_err)

        if isinstance(raw_err, dict):
            ok_val = raw_err.get("ok")
            code_val = raw_err.get("error_code") or raw_err.get("error_type")
            if ok_val is False or (bool(code_val) and ok_val is not True):
                code = getattr(code_val, "name", None) or str(code_val or "INTERNAL")
                msg = str(
                    raw_err.get("error")
                    or raw_err.get("message")
                    or raw_err.get("error_message")
                    or raw_err.get("error_type")
                    or ""
                )
                hint = raw_err.get("resolution_hint") or raw_err.get("hint") or None
                return NormalizedError(
                    is_error=True,
                    error_code=code,
                    error_message=msg,
                    resolution_hint=hint,
                )
            if ok_val is True:
                return NormalizedError(
                    is_error=False,
                    error_code="",
                    error_message="",
                    resolution_hint=None,
                )
        return super().normalize_error(raw_err)


class JsonStringEnvelopeAdapter(AdapterBase):
    """Adapter for sync v2 decorators using JSON-string MCP returns.

    Event names (spec §4.2): mcp.call_start, mcp.call_end, mcp.tool_error.
    Response shape: JSON string for success and error.
    """

    ALLOWED_NAMES = frozenset({"mcp.call_start", "mcp.call_end", "mcp.tool_error"})

    def shape_ok(self, tool_name: str, result: Any) -> Any:
        """Shape success: passthrough str; serialize dict/other to JSON."""
        if isinstance(result, str):
            return result
        return json.dumps(result, sort_keys=True)

    def shape_error(self, tool_name: str, exc: BaseException, **fields: Any) -> Any:
        """Shape error: JSON string envelope."""
        payload: dict[str, Any] = {"ok": False, "error": str(exc)}
        payload.update(fields)
        return json.dumps(payload, sort_keys=True)

    def _normalize_dict_payload(self, data: dict[str, Any]) -> NormalizedError:
        ok_val = data.get("ok")
        code_val = data.get("error_code")
        if ok_val is False or (bool(code_val) and ok_val is not True):
            code = getattr(code_val, "name", None) or str(code_val or "INTERNAL")
            msg = str(data.get("error") or data.get("message") or "")
            hint = data.get("resolution_hint") or data.get("hint") or None
            return NormalizedError(
                is_error=True,
                error_code=code,
                error_message=msg,
                resolution_hint=hint,
            )
        if ok_val is True:
            return NormalizedError(
                is_error=False,
                error_code="",
                error_message="",
                resolution_hint=None,
            )
        return super().normalize_error(data)

    def normalize_error(self, raw_err: Any) -> NormalizedError:
        """Normalize JSON-string or dict return into NormalizedError."""
        if isinstance(raw_err, NormalizedError):
            return raw_err
        if isinstance(raw_err, BaseException):
            return self.normalize_exception(raw_err)

        if isinstance(raw_err, str):
            try:
                decoded = json.loads(raw_err)
            except (json.JSONDecodeError, TypeError, ValueError):
                return NormalizedError(
                    is_error=False,
                    error_code="",
                    error_message="",
                    resolution_hint=None,
                )
            if isinstance(decoded, dict):
                return self._normalize_dict_payload(decoded)
            return NormalizedError(
                is_error=False,
                error_code="",
                error_message="",
                resolution_hint=None,
            )

        if isinstance(raw_err, dict):
            return self._normalize_dict_payload(raw_err)

        return super().normalize_error(raw_err)


class ErrorMessageEnvelopeAdapter(AdapterBase):
    """Adapter for async MCP tools returning dict/list payloads and {error, message} faults.

    Event names (spec §4.2): mcp.call_start, mcp.call_end, mcp.tool_error.
    Response shape: dict/list passthrough; errors use ``{error, message}``.
    """

    ALLOWED_NAMES = frozenset({"mcp.call_start", "mcp.call_end", "mcp.tool_error"})

    def __init__(self, *, default_error_code: str = "TOOL_ERROR") -> None:
        self._default_error_code = default_error_code

    def shape_ok(self, tool_name: str, result: Any) -> Any:
        """Shape success: passthrough dict/list results."""
        if isinstance(result, (dict, list)):
            return result
        return {"result": result}

    def shape_error(self, tool_name: str, exc: BaseException, **fields: Any) -> Any:
        """Shape error: standard ``{error, message}`` envelope."""
        return {"error": type(exc).__name__, "message": str(exc)}

    def normalize_error(self, raw_err: Any) -> NormalizedError:
        """Normalize ``{error, message}`` dict or tool error."""
        if isinstance(raw_err, NormalizedError):
            return raw_err
        if isinstance(raw_err, BaseException):
            return self.normalize_exception(raw_err)

        if isinstance(raw_err, dict):
            ok_val = raw_err.get("ok")
            if ok_val is True:
                return NormalizedError(
                    is_error=False,
                    error_code="",
                    error_message="",
                    resolution_hint=None,
                )

            err_field = raw_err.get("error")
            has_non_empty_error = isinstance(err_field, str) and bool(err_field)

            if (has_non_empty_error and ok_val is not True) or ok_val is False:
                code = str(raw_err.get("error_code") or self._default_error_code)
                msg = str(raw_err.get("message") or err_field or "")
                hint = raw_err.get("resolution_hint") or None
                return NormalizedError(
                    is_error=True,
                    error_code=code,
                    error_message=msg,
                    resolution_hint=hint,
                )
            return NormalizedError(
                is_error=False,
                error_code="",
                error_message="",
                resolution_hint=None,
            )

        return NormalizedError(
            is_error=False,
            error_code="",
            error_message="",
            resolution_hint=None,
        )


def __getattr__(name: str) -> Any:
    """Delegate deprecated v0.1.x adapter class aliases to ``_legacy_aliases``."""
    from cisternal.adapters import _legacy_aliases

    if name in _legacy_aliases.__all__:
        return getattr(_legacy_aliases, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
