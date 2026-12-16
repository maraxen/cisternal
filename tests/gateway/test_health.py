"""FR-7 and the FR-1 route rule: GET /health reports child states and nothing else, and every
other route is refused until the Task 2 authorization hook lands."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from fastmcp import Client

from cisternal.gateway.access import UNCONFIGURED
from cisternal.gateway.server import Gateway, GatewayApp, authorize_request, build_app
from tests.gateway.helpers import FAST_SUPERVISOR, TOY_SERVER, toy_config


async def asgi_request(app: Any, method: str, path: str) -> tuple[int, Any, bytes]:
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": [(b"host", b"tools.praxia.systems")],
        "query_string": b"",
        "root_path": "",
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("test", 1),
        "http_version": "1.1",
    }
    messages: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        messages.append(message)

    await app(scope, receive, send)
    status = messages[0]["status"]
    body = b"".join(m.get("body", b"") for m in messages[1:])
    return status, (json.loads(body) if body else None), body


def test_unconfigured_hook_denies_everything() -> None:
    # Task 2 changed this hook's meaning: with no [access] table it still fails closed (401),
    # the same as Rust's Unconfigured mode. The Access check runs only when [access] is set.
    assert asyncio.run(authorize_request({"path": "/mcp"})) == UNCONFIGURED


def test_health_is_public_and_reports_states_without_paths() -> None:
    config = toy_config()

    async def scenario() -> None:
        gateway = Gateway(config, **FAST_SUPERVISOR)
        app = build_app(gateway)
        assert isinstance(app, GatewayApp)
        status, payload, raw = await asgi_request(app, "GET", "/health")
        assert status == 200
        assert payload["plugins"]["toy"]["state"] == "starting"

        async with gateway.running(), Client(gateway.mcp) as client:
            await client.call_tool("toy_safe_ping", {})
            _status, payload, raw = await asgi_request(app, "GET", "/health")
            assert payload["plugins"]["toy"]["state"] == "running"
            assert payload["plugins"]["toy"]["exit_code"] is None

        # No command, path, environment or workdir may leak into the health body.
        text = raw.decode()
        assert str(TOY_SERVER) not in text
        assert sys.executable not in text
        assert str(gateway.supervisors["toy"].workdir) not in text

    asyncio.run(scenario())


def test_every_other_route_is_refused_without_authorization() -> None:
    config = toy_config()

    async def scenario() -> None:
        app = build_app(Gateway(config, **FAST_SUPERVISOR))
        for method, path in [("POST", "/mcp"), ("GET", "/mcp"), ("POST", "/health"), ("GET", "/")]:
            status, payload, _raw = await asgi_request(app, method, path)
            assert status == 401, (method, path)
            assert payload == {"error": "unauthorized"}

    asyncio.run(scenario())


def test_health_route_is_gated_only_by_method_and_path() -> None:
    config = toy_config()

    async def scenario() -> None:
        app = build_app(Gateway(config, **FAST_SUPERVISOR))
        status, _payload, _raw = await asgi_request(app, "GET", "/health/extra")
        assert status == 401

    asyncio.run(scenario())
