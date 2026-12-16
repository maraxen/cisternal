"""The gateway: MCP over streamable HTTP on a unix socket, or on 127.0.0.1 (FR-1, FR-4, FR-7).

Layers, outside in:

1. ``GatewayApp`` (ASGI). ``GET /health`` is the only route answered without authorization.
   Every other request goes through the FR-2 hook. Without an ``[access]`` table the hook refuses
   everything (401); with one, it is ``AccessAuthorizer`` (``access.py``).
2. The FastMCP app. It serves only the allowlisted tools (Visibility transforms, spike S2).
3. ``_CallGuard``. It refuses unknown names and bad arguments before a child sees the call, and
   answers ``plugin_unavailable`` while a child is inside its backoff.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import stat
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, MutableMapping
from pathlib import Path
from typing import Any

import uvicorn
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server import create_proxy
from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import Middleware
from fastmcp.server.transforms.visibility import Visibility

from cisternal.gateway.access import (
    IDENTITY_STATE_KEY,
    UNCONFIGURED,
    Refusal,
    VerifiedIdentity,
    build_access_authorizer,
)
from cisternal.gateway.args import ArgumentRefused, check_arguments
from cisternal.gateway.audit import AuditLog, build_record, client_family, resolve_audit_path
from cisternal.gateway.children import ChildSupervisor, PluginUnavailable, cancel_task
from cisternal.gateway.config import (
    LOOPBACK_HOST,
    ConfigError,
    GatewayConfig,
    PluginSpec,
    ToolSpec,
    load_config,
    require_access,
)
from cisternal.gateway.compat import require_private_api
from cisternal.gateway.limits import RETRY_AFTER_S, ConcurrencyLimiter, RateLimited
from cisternal.gateway.perms import check_startup_secrets

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"
HEALTH_PATH = "/health"
SLURM_ID = re.compile(r"[0-9]{1,10}")

# Return None to allow a request, or a Refusal to answer it. A plain bool is still accepted
# (True allows, False is a 401) so older test hooks keep working.
AuthorizeHook = Callable[[MutableMapping[str, Any]], Awaitable[Refusal | bool | None]]


async def authorize_request(scope: MutableMapping[str, Any]) -> Refusal:
    """The hook used when no ``[access]`` table is configured: refuse everything (fail closed).

    The gateway answers only ``GET /health`` in that state, as Rust's ``Unconfigured`` mode does.
    """
    del scope
    return UNCONFIGURED


def _refusal_of(result: Refusal | bool | None) -> Refusal | None:
    if result is None or result is True:
        return None
    if isinstance(result, Refusal):
        return result
    return Refusal(401, "unauthorized", "hook_refused")


def _error(code: str, **fields: Any) -> str:
    return json.dumps({"error": code, **fields}, sort_keys=True)


class Gateway:
    """Config, child supervisors and the FastMCP app that serves their allowlisted tools."""

    def __init__(
        self,
        config: GatewayConfig,
        *,
        audit: AuditLog | None = None,
        **supervisor_options: Any,
    ) -> None:
        self.config = config
        # None means no audit lines are written (tests); make_server always passes a log.
        self.audit = audit
        self.limiter = ConcurrencyLimiter(
            config.limits.max_in_flight, config.limits.cluster_read_per_plugin
        )
        self.served: dict[str, tuple[PluginSpec, ToolSpec]] = config.served_names()
        self.supervisors: dict[str, ChildSupervisor] = {
            plugin.name: ChildSupervisor(
                plugin.name,
                plugin.command,
                plugin.args,
                plugin.env,
                **supervisor_options,
            )
            for plugin in config.plugins
        }
        self.mcp = self._build_mcp()

    def _build_mcp(self) -> FastMCP:
        # No FastMCP lifespan here: FastMCP runs it for in-memory clients too, which would start
        # a second set of supervisors. The ASGI wrapper owns the supervisors' lifetime instead.
        mcp = FastMCP("cisternal-gateway")
        for plugin in self.config.plugins:
            proxy = create_proxy(self.supervisors[plugin.name].transport, mode="auto")
            mcp.mount(proxy, namespace=plugin.name)
        mcp.add_transform(Visibility(False, match_all=True))
        # Only tools are enabled. Prompts and resources are not served (S1), so a child prompt or
        # resource whose name matches a served tool stays hidden.
        mcp.add_transform(Visibility(True, names=set(self.served), components={"tool"}))
        mcp.add_middleware(_CallGuard(self))
        return mcp

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[Gateway]:
        """Start every child's supervisor for the duration of the block."""
        tasks = [
            asyncio.create_task(supervisor.supervise(), name=f"supervise-{name}")
            for name, supervisor in self.supervisors.items()
        ]
        try:
            yield self
        finally:
            for task in tasks:
                await cancel_task(task)
            for supervisor in self.supervisors.values():
                await supervisor.stop()

    def health(self) -> dict[str, Any]:
        """FR-7 payload: each child's state and retry time. No paths, commands or identities."""
        return {
            "status": "ok",
            "plugins": {name: sup.status() for name, sup in self.supervisors.items()},
        }

    def record(
        self,
        *,
        outcome: str,
        tool: str | None,
        identity: VerifiedIdentity | None,
        user_agent: str | None,
        started: float,
        error: str | None,
        remote: str | None = None,
        slurm_id: str | None = None,
    ) -> None:
        """Write one FR-5 audit line. A write failure is logged and never fails the call."""
        if self.audit is None:
            return
        record = build_record(
            outcome=outcome,
            tool=tool,
            email=identity.subject if identity is not None else None,
            sub=identity.jwt_sub if identity is not None else None,
            client=client_family(user_agent),
            duration_ms=(time.monotonic() - started) * 1000,
            remote=remote,
            slurm_id=slurm_id,
            error=error,
        )
        try:
            self.audit.write(record)
        except OSError:
            logger.error("audit write failed (outcome %s); the call was not affected", outcome)


class _CallGuard(Middleware):
    """Refuse unserved names, bad arguments and over-limit calls; audit every call's outcome.

    Order: allowlist, arguments, plugin availability, concurrency slot, child. A refusal before
    the child is reached never spawns or touches it.
    """

    def __init__(self, gateway: Gateway) -> None:
        self._gateway = gateway

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        gateway = self._gateway
        name = context.message.name
        arguments = context.message.arguments or {}
        started = time.monotonic()
        identity, user_agent = _request_context()
        remote, slurm_id = _loggable_args(arguments, gateway.config.remotes)

        def audit(outcome: str, error: str | None = None) -> None:
            gateway.record(
                outcome=outcome,
                tool=name if name in gateway.served else None,
                identity=identity,
                user_agent=user_agent,
                started=started,
                error=error,
                remote=remote,
                slurm_id=slurm_id,
            )

        entry = gateway.served.get(name)
        # The middleware runs before the Visibility lookup, so unserved names are refused here.
        if entry is None:
            audit("refused", "unknown_tool")
            raise ToolError(f"Unknown tool: '{name}'")
        plugin, tool = entry
        try:
            check_arguments(tool.args, arguments, gateway.config.remotes)
        except ArgumentRefused as exc:
            audit("refused", "bad_argument")
            raise ToolError(
                _error("bad_argument", tool=name, argument=exc.argument, reason=exc.reason)
            ) from None
        supervisor = gateway.supervisors[plugin.name]
        if not _gate_passes(supervisor):
            audit("child_failed", "plugin_unavailable")
            raise ToolError(_unavailable_error(supervisor, name)) from None
        try:
            with gateway.limiter.slot(plugin.name, tool.risk):
                try:
                    async with asyncio.timeout(gateway.config.limits.call_timeout_s):
                        result = await call_next(context)
                except TimeoutError:
                    # S2: a wedged child is alive, so only this timeout frees the slot. The
                    # with-block exits with the error, which releases the slot.
                    audit("child_failed", "timeout")
                    raise ToolError(
                        _error("timeout", tool=name, retry_after_s=RETRY_AFTER_S)
                    ) from None
                except asyncio.CancelledError:
                    # A client disconnect cancels the call. It is a BaseException, so the branch
                    # below would miss it: write the one line here, then let the cancel go on.
                    audit("child_failed", "cancelled")
                    raise
                except Exception as exc:
                    if not _gate_passes(supervisor):
                        audit("child_failed", "plugin_unavailable")
                        raise ToolError(_unavailable_error(supervisor, name)) from None
                    outcome, code = _classify_exception(exc)
                    audit(outcome, code)
                    raise
        except RateLimited as exc:
            audit("refused", "rate_limited")
            raise ToolError(
                _error(
                    "rate_limited",
                    tool=name,
                    limit=exc.scope,
                    retry_after_s=exc.retry_after_s,
                )
            ) from None
        code = _result_error(result)
        if code is None:
            audit("ok")
        else:
            audit("tool_error", code)
        return result

    # S1: the gateway serves tools only. Visibility already hides prompts and resources; these
    # hooks are the second guard. List calls answer empty, and get or read calls are refused.
    async def on_list_prompts(self, context: Any, call_next: Any) -> list:
        del context, call_next
        return []

    async def on_list_resources(self, context: Any, call_next: Any) -> list:
        del context, call_next
        return []

    async def on_list_resource_templates(self, context: Any, call_next: Any) -> list:
        del context, call_next
        return []

    async def on_get_prompt(self, context: Any, call_next: Any) -> Any:
        del context, call_next
        raise ToolError("Not served: the gateway serves tools only")

    async def on_read_resource(self, context: Any, call_next: Any) -> Any:
        del context, call_next
        raise ToolError("Not served: the gateway serves tools only")


def _gate_passes(supervisor: ChildSupervisor) -> bool:
    try:
        supervisor.gate()
    except PluginUnavailable:
        return False
    return True


def _unavailable_error(supervisor: ChildSupervisor, tool_name: str) -> str:
    try:
        supervisor.gate()
    except PluginUnavailable as exc:
        return _error(
            "plugin_unavailable",
            tool=tool_name,
            plugin=exc.plugin,
            retry_after_s=exc.retry_after_s,
        )
    # The gate reopened between the check and this call: report it as still unavailable.
    return _error("plugin_unavailable", tool=tool_name, plugin=supervisor.plugin, retry_after_s=1)


def _classify_exception(exc: Exception) -> tuple[str, str]:
    """Outcome and error code for a child call that raised, and it was not a gateway refusal."""
    if isinstance(exc, ToolError):
        # The child's tool reported an error; its structured code is kept when it has one.
        code = _json_error_code(str(exc)) or "unspecified"
        if code == "plugin_unavailable":
            return "child_failed", code
        return "tool_error", code
    if isinstance(exc, TimeoutError):
        return "child_failed", "timeout"
    return "child_failed", "child_crashed"


def _json_error_code(text: str) -> str | None:
    """The string ``error`` of a JSON object in ``text``, or None."""
    try:
        payload = json.loads(text[text.find("{") :]) if "{" in text else None
    except ValueError:
        return None
    if isinstance(payload, dict) and isinstance(payload.get("error"), str):
        return payload["error"] or "unspecified"
    return None


def _result_error(result: Any) -> str | None:
    """The outcome code for a child result: its ``error`` field, or the error of a raised tool.

    A child tool that raises returns an error result (``is_error``) whose text is not a JSON
    object, so the field check alone would audit it ok (M1). Such a result is ``unspecified``
    unless its text carries a JSON ``error`` code.
    """
    code = _payload_error(result)
    if code is not None:
        return code
    if getattr(result, "is_error", False) is True:
        for block in getattr(result, "content", None) or []:
            text = getattr(block, "text", None)
            if text:
                found = _json_error_code(text)
                if found is not None:
                    return found
        return "unspecified"
    return None


def _payload_error(result: Any) -> str | None:
    """The ``error`` code of a child result, or None when it carries no error field.

    A result carries an error when its structured content or a JSON text block has an ``error``
    key. Its value is the code; an empty or non-string value is recorded as ``unspecified``.
    """
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict) and "error" in structured:
        value = structured["error"]
        return value if isinstance(value, str) and value else "unspecified"
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if not text or not text.lstrip().startswith("{"):
            continue
        try:
            payload = json.loads(text)
        except ValueError:
            continue
        if isinstance(payload, dict) and "error" in payload:
            value = payload["error"]
            return value if isinstance(value, str) and value else "unspecified"
    return None


def _loggable_args(
    arguments: Mapping[str, Any], remotes: tuple[str, ...]
) -> tuple[str | None, str | None]:
    """The ``remote`` and ``slurm_id`` values for the audit line, only when they are valid.

    An invalid value is logged as null, so a caller cannot write arbitrary text into the log.
    """
    remote = arguments.get("remote")
    slurm_id = arguments.get("slurm_id")
    return (
        remote if isinstance(remote, str) and remote in remotes else None,
        slurm_id if isinstance(slurm_id, str) and SLURM_ID.fullmatch(slurm_id) else None,
    )


def _request_context() -> tuple[VerifiedIdentity | None, str | None]:
    """The verified identity and User-Agent of the HTTP request carrying this tool call.

    Outside an HTTP request (the in-memory client in tests) both are None.
    """
    try:
        request = get_http_request()
    except RuntimeError:
        return None, None
    return _scope_identity(request.scope), request.headers.get("user-agent")


def _scope_identity(scope: Mapping[str, Any]) -> VerifiedIdentity | None:
    state = scope.get("state")
    if isinstance(state, Mapping):
        identity = state.get(IDENTITY_STATE_KEY)
        if isinstance(identity, VerifiedIdentity):
            return identity
    return None


def _scope_user_agent(scope: Mapping[str, Any]) -> str | None:
    for name, value in scope.get("headers") or []:
        if name.lower() == b"user-agent":
            return value.decode("latin-1")
    return None


def _came_through_tunnel(scope: Mapping[str, Any], hostname: str | None) -> bool:
    """True when a request carries the public Host or any Cloudflare ``Cf-*`` header (FR-7).

    cloudflared sends the public hostname as Host and adds ``Cf-Ray`` and friends. Either one
    means the request came from outside, so it must not see the health body.
    """
    headers = list(scope.get("headers") or [])
    if any(name.lower().startswith(b"cf-") for name, _value in headers):
        return True
    if hostname is None:
        return False
    for name, value in headers:
        if name.lower() == b"host":
            host = value.decode("latin-1").strip().lower().split(":", 1)[0]
            if host == hostname:
                return True
    return False


async def _send_json(send: Any, status: int, payload: Mapping[str, Any]) -> None:
    body = json.dumps(payload, sort_keys=True).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class GatewayApp:
    """ASGI wrapper: health is public, everything else needs ``authorize``."""

    def __init__(
        self,
        inner: Any,
        gateway: Gateway,
        authorize: AuthorizeHook,
    ) -> None:
        self._inner = inner
        self._gateway = gateway
        self._authorize = authorize

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            # Children start before the inner app's startup completes, and stop after its shutdown.
            async with self._gateway.running():
                await self._inner(scope, receive, send)
            return
        if kind == "http" and scope["method"] == "GET" and scope["path"] == HEALTH_PATH:
            # Health is for local operators only. A request that came through the tunnel is
            # answered as if the route did not exist (FR-7, FR-16).
            if _came_through_tunnel(scope, self._gateway.config.server.hostname):
                await _send_json(send, 404, {"error": "not_found"})
                return
            await _send_json(send, 200, self._gateway.health())
            return
        # Start the clock before authorization, so duration covers the Access check too.
        started = time.monotonic()
        refusal = _refusal_of(await self._authorize(scope))
        if refusal is not None:
            logger.debug("refused %s %s: %s", kind, scope.get("path"), refusal.reason)
            # An auth refusal happens before any tool name is known, so the line has tool null.
            # A 403 still carries the verified identity, which the authorizer stored in the scope.
            if kind == "http":
                self._gateway.record(
                    outcome="refused",
                    tool=None,
                    identity=_scope_identity(scope),
                    user_agent=_scope_user_agent(scope),
                    started=started,
                    error=refusal.reason,
                )
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await _send_json(send, refusal.status, {"error": refusal.error})
            return
        await self._inner(scope, receive, send)


def build_app(gateway: Gateway, *, authorize: AuthorizeHook = authorize_request) -> GatewayApp:
    # FastMCP's own Host/Origin guard is off, set explicitly so an environment variable cannot
    # turn it on or off. The Access Host check in Task 2 (FR-2) is the guard that matters here.
    # Stateless (S6): no session id is issued, so there is no session to share between callers or
    # to leak. The Access identity is checked on every request, and each request carries its own.
    inner = gateway.mcp.http_app(
        path=MCP_PATH,
        transport="streamable-http",
        host_origin_protection=False,
        stateless_http=True,
    )
    return GatewayApp(inner, gateway, authorize)


def prepare_socket_dir(socket_path: Path) -> None:
    """Create or check the socket directory: mode 0700, owned by this account (FR-1, FR-16)."""
    parent = socket_path.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = parent.stat()
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise ConfigError(f"socket directory {parent} must be mode 0700 and owned by this account")
    if socket_path.is_symlink() or socket_path.exists():
        if not stat.S_ISSOCK(socket_path.lstat().st_mode):
            raise ConfigError(f"{socket_path} exists and is not a socket")
        socket_path.unlink()


def default_authorizer(config: GatewayConfig) -> AuthorizeHook:
    """The Access hook when ``[access]`` and ``[server] hostname`` are set, else fail closed."""
    if config.access.team_domain is None or config.server.hostname is None:
        return authorize_request
    return build_access_authorizer(config)


class OwnerOnlyUnixServer(uvicorn.Server):
    """uvicorn's startup sets a unix socket to 0666 (uvicorn/server.py:164). The directory is
    0700, but the socket itself should not be wider than its owner, so reset it to 0600 right
    after uvicorn creates it."""

    async def startup(self, sockets: Any = None) -> None:
        await super().startup(sockets=sockets)
        if self.config.uds is not None:
            os.chmod(self.config.uds, 0o600)


def make_server(
    config: GatewayConfig,
    *,
    authorize: AuthorizeHook | None = None,
    **supervisor_options: Any,
) -> tuple[uvicorn.Server, Gateway]:
    """Build the uvicorn server for a config. Raises ``ConfigError`` for an unsafe listener.

    With no ``authorize`` hook, the Access check is built from the config. Nothing is fetched
    until a request arrives.
    """
    path, source = resolve_audit_path(config.audit.path)
    logger.info("audit log %s (decided by %s)", path, source)
    gateway = Gateway(config, audit=AuditLog(path, source=source), **supervisor_options)
    hook = authorize if authorize is not None else default_authorizer(config)
    app = build_app(gateway, authorize=hook)
    listen = config.server
    if listen.socket_path is not None:
        prepare_socket_dir(listen.socket_path)
        uv_config = uvicorn.Config(app, uds=str(listen.socket_path), lifespan="on")
    else:
        uv_config = uvicorn.Config(app, host=LOOPBACK_HOST, port=listen.port or 0, lifespan="on")
    if listen.socket_path is not None:
        return OwnerOnlyUnixServer(uv_config), gateway
    return uvicorn.Server(uv_config), gateway


async def serve(config: GatewayConfig) -> None:
    require_access(config)
    server, _gateway = make_server(config, authorize=build_access_authorizer(config))
    await server.serve()


def default_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "cisternal-gateway" / "gateway.toml"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cisternal-gateway")
    sub = parser.add_subparsers(dest="command", required=True)
    serve_parser = sub.add_parser("serve", help="serve the allowlisted tools")
    serve_parser.add_argument("--config", type=Path, default=default_config_path())
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    try:
        require_private_api()  # S3: refuse to start on a fastmcp or mcp that lacks what we read
        config = load_config(args.config)
        check_startup_secrets(args.config, config)  # FR-16: refuse loose secret files
        asyncio.run(serve(config))
    except ConfigError as exc:
        sys.stderr.write(f"cisternal-gateway: {exc}\n")
        return 2
    return 0


def cli() -> None:
    raise SystemExit(main())
