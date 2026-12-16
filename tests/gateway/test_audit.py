"""FR-5: the audit log. One JSONL line per tool call, a fixed outcome set, 0600 file, no secrets.

Tool calls run through the in-memory client, which has no HTTP request, so identity and
User-Agent are absent there. The HTTP-layer tests drive ``GatewayApp`` directly with an ASGI
scope, so the refusal lines and the scope identity can be checked without a socket.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import threading
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from cisternal.gateway.access import IDENTITY_STATE_KEY, FORBIDDEN, Refusal, VerifiedIdentity
from cisternal.gateway.audit import (
    RECORD_FIELDS,
    AuditLog,
    build_record,
    client_family,
    resolve_audit_path,
)
from cisternal.gateway.server import Gateway, GatewayApp
from tests.gateway.helpers import FAST_SUPERVISOR, gateway_config_dict, toy_plugin

CLUSTER_ARGS = {
    "remote": {"type": "string", "remote": True, "required": True},
    "slurm_id": {"type": "string", "pattern": r"^[0-9]{1,10}$", "required": True},
}

TOOLS = [
    {"name": "safe_ping", "risk": "read"},
    {"name": "crash", "risk": "read"},
    {"name": "structured_error", "risk": "read"},
    {"name": "slow", "risk": "read"},
    {"name": "slow_cluster", "risk": "cluster_read", "args": CLUSTER_ARGS},
    {"name": "echo", "risk": "cluster_read", "args": CLUSTER_ARGS},
    {"name": "raise_plain", "risk": "read"},
    {"name": "raise_coded", "risk": "read"},
]


def _read_lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def _gateway(
    tmp_path: Path, *, env: dict[str, str] | None = None, **limits: Any
) -> tuple[Gateway, Path]:
    log_path = tmp_path / "state" / "audit.jsonl"
    config_dict = gateway_config_dict(plugins=[toy_plugin(tools=TOOLS, env=env or {})])
    if limits:
        config_dict["limits"] = limits
    from cisternal.gateway.config import parse_config

    gateway = Gateway(parse_config(config_dict), audit=AuditLog(log_path), **FAST_SUPERVISOR)
    return gateway, log_path


def test_child_tool_that_raises_is_audited_as_tool_error_not_ok(tmp_path: Path) -> None:
    # M1: a child tool that raises returns an error result (is_error) whose text is not a JSON
    # object. It must never be audited ok. A structured code in the text is kept.
    gateway, log_path = _gateway(tmp_path)

    async def scenario() -> None:
        async with gateway.running(), Client(gateway.mcp) as client:
            with pytest.raises(ToolError):
                await client.call_tool("toy_raise_plain", {})
            with pytest.raises(ToolError):
                await client.call_tool("toy_raise_coded", {})

    asyncio.run(scenario())
    lines = _read_lines(log_path)
    assert [(line["outcome"], line["error"]) for line in lines] == [
        ("tool_error", "unspecified"),
        ("tool_error", "cluster_auth_unavailable"),
    ]


def test_ok_outcome_is_written(tmp_path: Path) -> None:
    gateway, log_path = _gateway(tmp_path)

    async def scenario() -> None:
        async with gateway.running(), Client(gateway.mcp) as client:
            result = await client.call_tool("toy_safe_ping", {})
            assert result.data == "pong"

    asyncio.run(scenario())
    (line,) = _read_lines(log_path)
    assert line["outcome"] == "ok"
    assert line["tool"] == "toy_safe_ping"
    assert line["error"] is None
    assert line["client"] == "other"
    assert line["email"] is None and line["sub"] is None
    assert line["remote"] is None and line["slurm_id"] is None
    assert line["duration_ms"] >= 0
    assert line["time"].endswith("+00:00")


def test_child_structured_error_is_tool_error_never_ok(tmp_path: Path) -> None:
    gateway, log_path = _gateway(tmp_path)

    async def scenario() -> None:
        async with gateway.running(), Client(gateway.mcp) as client:
            result = await client.call_tool("toy_structured_error", {})
            assert result.data == {"error": "no_such_job", "detail": "job 1 is not known"}

    asyncio.run(scenario())
    (line,) = _read_lines(log_path)
    assert line["outcome"] == "tool_error"
    assert line["error"] == "no_such_job"
    assert line["tool"] == "toy_structured_error"


def test_bad_argument_is_refused(tmp_path: Path) -> None:
    gateway, log_path = _gateway(tmp_path)

    async def scenario() -> None:
        async with gateway.running(), Client(gateway.mcp) as client:
            with pytest.raises(ToolError):
                await client.call_tool("toy_echo", {"remote": "engaging", "slurm_id": "1_2"})

    asyncio.run(scenario())
    (line,) = _read_lines(log_path)
    assert line["outcome"] == "refused"
    assert line["error"] == "bad_argument"
    assert line["tool"] == "toy_echo"
    assert line["slurm_id"] is None  # an invalid value is never copied into the log


def test_unknown_tool_is_refused_with_null_tool_name(tmp_path: Path) -> None:
    gateway, log_path = _gateway(tmp_path)

    async def scenario() -> None:
        async with gateway.running(), Client(gateway.mcp) as client:
            with pytest.raises(ToolError, match="Unknown tool"):
                await client.call_tool("toy_danger_touch", {})

    asyncio.run(scenario())
    (line,) = _read_lines(log_path)
    assert line["outcome"] == "refused"
    assert line["error"] == "unknown_tool"
    assert line["tool"] is None  # an unserved name is not recorded


def test_child_crash_is_child_failed(tmp_path: Path) -> None:
    gateway, log_path = _gateway(tmp_path)

    async def scenario() -> None:
        async with gateway.running(), Client(gateway.mcp) as client:
            with pytest.raises(Exception):
                await client.call_tool("toy_crash", {})

    asyncio.run(scenario())
    (line,) = _read_lines(log_path)
    assert line["outcome"] == "child_failed"
    assert line["tool"] == "toy_crash"


def test_plugin_unavailable_is_child_failed(tmp_path: Path) -> None:
    gateway, log_path = _gateway(tmp_path)

    async def scenario() -> None:
        async with gateway.running(), Client(gateway.mcp) as client:
            with pytest.raises(Exception):
                await client.call_tool("toy_crash", {})
            # The child is now down and inside its backoff: the next call never reaches it.
            with pytest.raises(ToolError, match="plugin_unavailable"):
                await client.call_tool("toy_safe_ping", {})

    asyncio.run(scenario())
    lines = _read_lines(log_path)
    assert [line["outcome"] for line in lines][-1] == "child_failed"
    assert lines[-1]["error"] == "plugin_unavailable"


def test_refusal_at_http_layer_has_null_tool_and_reason(tmp_path: Path) -> None:
    gateway, log_path = _gateway(tmp_path)

    async def deny(scope: dict[str, Any]) -> Refusal:
        return Refusal(401, "unauthorized", "invalid_signature_or_claims")

    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    app = GatewayApp(_NoInner(), gateway, deny)
    scope = _http_scope(headers=[(b"user-agent", b"curl/8.0")])
    asyncio.run(app(scope, receive, send))

    assert sent[0]["status"] == 401
    (line,) = _read_lines(log_path)
    assert line["outcome"] == "refused"
    assert line["tool"] is None
    assert line["error"] == "invalid_signature_or_claims"
    assert line["email"] is None and line["sub"] is None


def test_forbidden_refusal_keeps_verified_identity(tmp_path: Path) -> None:
    gateway, log_path = _gateway(tmp_path)
    identity = VerifiedIdentity(kind="email", subject="someone@example.org", jwt_sub="sub-123")

    async def deny(scope: dict[str, Any]) -> Refusal:
        scope.setdefault("state", {})[IDENTITY_STATE_KEY] = identity
        return FORBIDDEN

    app = GatewayApp(_NoInner(), gateway, deny)
    scope = _http_scope(headers=[(b"user-agent", b"Gemini-CLI/1.0")])
    asyncio.run(app(scope, _no_receive, _no_send))

    (line,) = _read_lines(log_path)
    assert line["outcome"] == "refused"
    assert line["error"] == "email_not_allowed"  # the reason code, not the HTTP error body
    assert line["email"] == "someone@example.org"
    assert line["sub"] == "sub-123"
    assert line["client"] == "gemini"


def test_health_is_not_audited(tmp_path: Path) -> None:
    gateway, log_path = _gateway(tmp_path)
    app = GatewayApp(_NoInner(), gateway, lambda scope: _allow())
    scope = _http_scope(method="GET", path="/health")
    asyncio.run(app(scope, _no_receive, _no_send))
    assert not log_path.exists()


def test_token_and_auth_headers_never_reach_the_file(tmp_path: Path) -> None:
    secret = "eyJSECRETTOKEN.abc.def"
    gateway, log_path = _gateway(tmp_path)
    identity = VerifiedIdentity(kind="email", subject="a@example.org", jwt_sub="sub-1")

    async def deny(scope: dict[str, Any]) -> Refusal:
        return Refusal(401, "unauthorized", "unauthorized")

    headers = [
        (b"cf-access-jwt-assertion", secret.encode()),
        (b"authorization", f"Bearer {secret}".encode()),
        (b"cookie", f"CF_Authorization={secret}".encode()),
        (b"user-agent", b"claude-code/2.0"),
    ]
    app = GatewayApp(_NoInner(), gateway, deny)
    asyncio.run(app(_http_scope(headers=headers), _no_receive, _no_send))

    forbidden_app = GatewayApp(
        _NoInner(),
        gateway,
        lambda scope: _forbid_with(scope, identity),
    )
    asyncio.run(forbidden_app(_http_scope(headers=headers), _no_receive, _no_send))

    text = log_path.read_text()
    assert secret not in text
    assert "CF_Authorization" not in text
    assert "Cf-Access" not in text.lower()
    for line in _read_lines(log_path):
        assert set(line) == set(RECORD_FIELDS)


def test_file_is_0600_and_directory_is_0700(tmp_path: Path) -> None:
    gateway, log_path = _gateway(tmp_path)

    async def scenario() -> None:
        async with gateway.running(), Client(gateway.mcp) as client:
            await client.call_tool("toy_safe_ping", {})

    asyncio.run(scenario())
    assert stat.S_IMODE(os.stat(log_path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(log_path.parent).st_mode) == 0o700


def test_existing_file_mode_is_tightened(tmp_path: Path) -> None:
    log_path = tmp_path / "audit.jsonl"
    log_path.write_text("")
    os.chmod(log_path, 0o644)
    AuditLog(log_path).write(_sample_record())
    assert stat.S_IMODE(os.stat(log_path).st_mode) == 0o600


def test_concurrent_writes_never_interleave(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    payload = "x" * 4096

    def writer(index: int) -> None:
        for n in range(50):
            log.write(_sample_record(error=f"{index}-{n}-{payload}"))

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    lines = _read_lines(tmp_path / "audit.jsonl")
    assert len(lines) == 8 * 50
    assert all(line["error"].endswith(payload) for line in lines)


@pytest.mark.parametrize(
    "user_agent, expected",
    [
        ("claude-code/2.0.1 (cli)", "claude"),
        ("Claude-Desktop", "claude"),
        ("gemini-cli/0.3 (linux)", "gemini"),
        ("Gemini Code Assist", "gemini"),
        ("curl/8.5.0", "other"),
        ("Mozilla/5.0", "other"),
        ("", "other"),
        (None, "other"),
    ],
)
def test_client_family_mapping(user_agent: str | None, expected: str) -> None:
    assert client_family(user_agent) == expected


def test_path_precedence_config_then_env_then_default(tmp_path: Path) -> None:
    explicit = tmp_path / "explicit.jsonl"
    env = {"XDG_STATE_HOME": str(tmp_path / "xdg")}
    assert resolve_audit_path(explicit, env, tmp_path) == (explicit, "config")
    assert resolve_audit_path(None, env, tmp_path) == (
        tmp_path / "xdg" / "cisternal-gateway" / "audit.jsonl",
        "env",
    )
    assert resolve_audit_path(None, {}, tmp_path) == (
        tmp_path / ".local" / "state" / "cisternal-gateway" / "audit.jsonl",
        "default",
    )


def test_relative_xdg_state_home_is_ignored(tmp_path: Path) -> None:
    path, source = resolve_audit_path(None, {"XDG_STATE_HOME": "relative/dir"}, tmp_path)
    assert source == "default"
    assert path == tmp_path / ".local" / "state" / "cisternal-gateway" / "audit.jsonl"


def test_config_audit_path_must_be_absolute() -> None:
    from cisternal.gateway.config import ConfigError, parse_config

    data = gateway_config_dict()
    data["audit"] = {"path": "relative/audit.jsonl"}
    with pytest.raises(ConfigError, match="absolute"):
        parse_config(data)


def test_unknown_outcome_is_rejected() -> None:
    with pytest.raises(ValueError):
        build_record(
            outcome="maybe",
            tool=None,
            email=None,
            sub=None,
            client="other",
            duration_ms=1.0,
            remote=None,
            slurm_id=None,
            error=None,
        )


def test_refusal_duration_includes_the_authorize_check(tmp_path: Path) -> None:
    """The clock starts before authorization, so a slow Access check shows in duration_ms."""
    gateway, log_path = _gateway(tmp_path)

    async def slow_deny(scope: dict[str, Any]) -> Refusal:
        await asyncio.sleep(0.05)
        return Refusal(401, "unauthorized", "unauthorized")

    app = GatewayApp(_NoInner(), gateway, slow_deny)
    asyncio.run(app(_http_scope(), _no_receive, _no_send))

    (line,) = _read_lines(log_path)
    assert line["outcome"] == "refused"
    assert line["duration_ms"] >= 40


# Helpers for the HTTP-layer tests.


class _NoInner:
    """Stands in for the FastMCP app: the HTTP tests here never reach it."""

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("the request should have been refused before the inner app")


async def _no_receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _no_send(message: dict[str, Any]) -> None:
    return None


async def _allow() -> None:
    return None


async def _forbid_with(scope: dict[str, Any], identity: VerifiedIdentity) -> Refusal:
    scope.setdefault("state", {})[IDENTITY_STATE_KEY] = identity
    return FORBIDDEN


def _http_scope(
    *,
    method: str = "POST",
    path: str = "/mcp",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> dict[str, Any]:
    return {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers or [],
    }


def _sample_record(error: str | None = None) -> dict[str, Any]:
    return build_record(
        outcome="ok",
        tool="toy_safe_ping",
        email=None,
        sub=None,
        client="other",
        duration_ms=1.0,
        remote=None,
        slurm_id=None,
        error=error,
    )
