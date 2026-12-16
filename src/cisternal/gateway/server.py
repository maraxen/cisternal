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
import stat
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import uvicorn
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server import create_proxy
from fastmcp.server.middleware import Middleware
from fastmcp.server.transforms.visibility import Visibility

from cisternal.gateway.access import UNCONFIGURED, Refusal, build_access_authorizer
from cisternal.gateway.args import ArgumentRefused, check_arguments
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

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"
HEALTH_PATH = "/health"

# Return None to allow a request, or a Refusal to answer it. A plain bool is still accepted
# (True allows, False is a 401) so older test hooks keep working.
AuthorizeHook = Callable[[Mapping[str, Any]], Awaitable[Refusal | bool | None]]


async def authorize_request(scope: Mapping[str, Any]) -> Refusal:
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

    def __init__(self, config: GatewayConfig, **supervisor_options: Any) -> None:
        self.config = config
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
        mcp.add_transform(Visibility(True, names=set(self.served)))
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


class _CallGuard(Middleware):
    """Refuse unserved names and bad arguments before the child sees the call (FR-4)."""

    def __init__(self, gateway: Gateway) -> None:
        self._gateway = gateway

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        name = context.message.name
        entry = self._gateway.served.get(name)
        # The middleware runs before the Visibility lookup, so unserved names are refused here.
        if entry is None:
            raise ToolError(f"Unknown tool: '{name}'")
        plugin, tool = entry
        try:
            check_arguments(
                tool.args, context.message.arguments or {}, self._gateway.config.remotes
            )
        except ArgumentRefused as exc:
            raise ToolError(
                _error("bad_argument", tool=name, argument=exc.argument, reason=exc.reason)
            ) from None
        supervisor = self._gateway.supervisors[plugin.name]
        _raise_if_unavailable(supervisor, name)
        try:
            return await call_next(context)
        except Exception:
            _raise_if_unavailable(supervisor, name)
            raise


def _raise_if_unavailable(supervisor: ChildSupervisor, tool_name: str) -> None:
    try:
        supervisor.gate()
    except PluginUnavailable as exc:
        raise ToolError(
            _error(
                "plugin_unavailable",
                tool=tool_name,
                plugin=exc.plugin,
                retry_after_s=exc.retry_after_s,
            )
        ) from None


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

    async def __call__(self, scope: Mapping[str, Any], receive: Any, send: Any) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            # Children start before the inner app's startup completes, and stop after its shutdown.
            async with self._gateway.running():
                await self._inner(scope, receive, send)
            return
        if kind == "http" and scope["method"] == "GET" and scope["path"] == HEALTH_PATH:
            await _send_json(send, 200, self._gateway.health())
            return
        refusal = _refusal_of(await self._authorize(scope))
        if refusal is not None:
            logger.debug("refused %s %s: %s", kind, scope.get("path"), refusal.reason)
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await _send_json(send, refusal.status, {"error": refusal.error})
            return
        await self._inner(scope, receive, send)


def build_app(gateway: Gateway, *, authorize: AuthorizeHook = authorize_request) -> GatewayApp:
    # FastMCP's own Host/Origin guard is off, set explicitly so an environment variable cannot
    # turn it on or off. The Access Host check in Task 2 (FR-2) is the guard that matters here.
    inner = gateway.mcp.http_app(
        path=MCP_PATH, transport="streamable-http", host_origin_protection=False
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
    gateway = Gateway(config, **supervisor_options)
    hook = authorize if authorize is not None else default_authorizer(config)
    app = build_app(gateway, authorize=hook)
    listen = config.server
    if listen.socket_path is not None:
        prepare_socket_dir(listen.socket_path)
        uv_config = uvicorn.Config(app, uds=str(listen.socket_path), lifespan="on")
    else:
        uv_config = uvicorn.Config(app, host=LOOPBACK_HOST, port=listen.port or 0, lifespan="on")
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
        config = load_config(args.config)
        asyncio.run(serve(config))
    except ConfigError as exc:
        sys.stderr.write(f"cisternal-gateway: {exc}\n")
        return 2
    return 0


def cli() -> None:
    raise SystemExit(main())
