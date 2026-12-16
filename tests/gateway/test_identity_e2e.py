"""FR-5 end to end: real MCP requests over loopback HTTP, two identities, stateless (S6).

The Access check is the production ``AccessAuthorizer`` on the in-memory key set from
test_access_jwt.py. Calls go through the full ASGI app, so the identity the audit line records is
the one the Access check verified for that request, not one left over from the session.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from joserfc.jwk import RSAKey

from cisternal.gateway.access import AccessAuthorizer, AccessVerifier
from cisternal.gateway.config import AccessSpec, parse_config
from cisternal.gateway.server import make_server
from tests.gateway.helpers import FAST_SUPERVISOR, gateway_config_dict, toy_plugin
from tests.gateway.test_access_jwt import AUDIENCE, HOSTNAME, TEAM_DOMAIN, FakeJwks, sign

EMAIL_A = "alice@example.org"
EMAIL_B = "bob@example.org"
CLAUDE_UA = "claude-code/2.0.1 (cli)"
GEMINI_UA = "gemini-cli/0.3.0 (linux)"
MCP_HEADERS = ("Content-Type: application/json", "Accept: application/json, text/event-stream")


@pytest.fixture(scope="module")
def private_keys() -> dict[str, RSAKey]:
    """In-memory RSA keys for this module only, the same shape as test_access_jwt.py."""
    return {
        kid: RSAKey.generate_key(2048, {"kid": kid, "alg": "RS256", "use": "sig"})
        for kid in ("test-key-1", "test-key-2")
    }


@pytest.fixture(scope="module")
def public_document(private_keys: dict[str, RSAKey]) -> dict[str, Any]:
    return {"keys": [key.as_dict(private=False) for key in private_keys.values()]}


def _token(private_keys: dict[str, Any], email: str, sub: str) -> str:
    now = int(time.time())
    return sign(
        private_keys,
        claims={"email": email, "sub": sub, "exp": now + 600, "nbf": now - 10, "iat": now - 10},
    )


async def _http(
    port: int,
    body: dict[str, Any] | None,
    *,
    headers: tuple[str, ...],
    method: str = "POST",
) -> tuple[int, dict[str, str], bytes]:
    payload = b"" if body is None else json.dumps(body).encode()
    lines = [
        f"{method} /mcp HTTP/1.1",
        f"Host: {HOSTNAME}",
        "Connection: close",
        f"Content-Length: {len(payload)}",
        *headers,
    ]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + payload)
    await writer.drain()
    data = await asyncio.wait_for(reader.read(), 20)
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    head, _, rest = data.partition(b"\r\n\r\n")
    status_line, *header_lines = head.decode("latin-1").split("\r\n")
    response_headers = {
        name.strip().lower(): value.strip()
        for name, _, value in (line.partition(":") for line in header_lines)
    }
    return int(status_line.split(" ", 2)[1]), response_headers, rest


def _auth_headers(token: str, user_agent: str, session: str | None) -> tuple[str, ...]:
    out = [*MCP_HEADERS, f"Cf-Access-Jwt-Assertion: {token}", f"User-Agent: {user_agent}"]
    if session is not None:
        out.append(f"mcp-session-id: {session}")
    return tuple(out)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextlib.asynccontextmanager
async def _serving(config: Any, authorizer: Any) -> AsyncIterator[None]:
    server, _gateway = make_server(config, authorize=authorizer, **FAST_SUPERVISOR)
    task = asyncio.create_task(server.serve())
    for _ in range(500):
        if server.started:
            break
        await asyncio.sleep(0.02)
    assert server.started, "uvicorn did not start"
    try:
        yield
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 15)


def _audit_lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_two_identities_in_one_session_are_audited_separately(
    tmp_path: Path, private_keys: dict[str, Any], public_document: dict[str, Any]
) -> None:
    audit_path = tmp_path / "audit.jsonl"
    port = _free_port()
    config = parse_config(
        {
            **gateway_config_dict(
                plugins=[toy_plugin(tools=[{"name": "safe_ping", "risk": "read"}])],
                server={"host": "127.0.0.1", "port": port},
            ),
            "audit": {"path": str(audit_path)},
        }
    )
    spec = AccessSpec(
        team_domain=TEAM_DOMAIN,
        audience=AUDIENCE,
        allowed_emails=(EMAIL_A, EMAIL_B),
    )
    verifier = AccessVerifier(spec, HOSTNAME, fetch=FakeJwks(public_document))
    authorizer = AccessAuthorizer(verifier, spec.allowed_emails)
    token_a = _token(private_keys, EMAIL_A, "sub-alice")
    token_b = _token(private_keys, EMAIL_B, "sub-bob")

    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    }
    initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}

    def call(request_id: int) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": "toy_safe_ping", "arguments": {}},
        }

    async def handshake(token: str, user_agent: str) -> None:
        # S6: the gateway runs stateless, so there is no session id to share or leak. Each
        # identity initializes for itself, and every request carries only its own token.
        status, resp, body = await _http(
            port, initialize, headers=_auth_headers(token, user_agent, None)
        )
        assert status == 200, body
        assert "mcp-session-id" not in resp
        status, _, _ = await _http(
            port, initialized, headers=_auth_headers(token, user_agent, None)
        )
        assert status in (200, 202)

    async def scenario() -> None:
        async with _serving(config, authorizer):
            await handshake(token_a, CLAUDE_UA)
            status, _, body = await _http(
                port, call(2), headers=_auth_headers(token_a, CLAUDE_UA, None)
            )
            assert status == 200 and b"pong" in body

            # A second identity with a Gemini User-Agent, with no shared state from the first.
            await handshake(token_b, GEMINI_UA)
            status, _, body = await _http(
                port, call(3), headers=_auth_headers(token_b, GEMINI_UA, None)
            )
            assert status == 200 and b"pong" in body

    asyncio.run(scenario())

    lines = _audit_lines(audit_path)
    assert [line["outcome"] for line in lines] == ["ok", "ok"]
    first, second = lines
    assert (first["email"], first["sub"], first["client"], first["tool"]) == (
        EMAIL_A,
        "sub-alice",
        "claude",
        "toy_safe_ping",
    )
    assert (second["email"], second["sub"], second["client"], second["tool"]) == (
        EMAIL_B,
        "sub-bob",
        "gemini",
        "toy_safe_ping",
    )

    text = audit_path.read_text()
    assert token_a not in text and token_b not in text
    assert "Cf-Access" not in text and "cf-access" not in text.lower()
