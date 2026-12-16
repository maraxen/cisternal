"""FR-1: the gateway listens on a 0700 unix socket directory, or on 127.0.0.1 only, serves
GET /health, and refuses every other route until the Task 2 authorization hook lands.

AF_UNIX paths are short, so these tests bind under a short mkdtemp in /tmp, not pytest's tmp_path.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import socket
import stat
import tempfile
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from cisternal.gateway.config import ConfigError, parse_config
from cisternal.gateway.server import OwnerOnlyUnixServer, authorize_request, make_server
from tests.gateway.helpers import FAST_SUPERVISOR, gateway_config_dict, toy_config


def test_make_server_uses_the_owner_only_unix_server(short_dir: Path) -> None:
    config = toy_config(server={"socket_path": str(short_dir / "run" / "gw.sock")})
    server, _gateway = make_server(config, authorize=authorize_request)
    assert isinstance(server, OwnerOnlyUnixServer)


def test_unix_socket_is_reset_to_owner_only_after_uvicorn_startup(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # uvicorn's startup sets a unix socket to 0666 (uvicorn/server.py:164). The owner-only server
    # sets it back to 0600 right after. A regular file stands in for the socket, so no bind here.
    target = short_dir / "gw.sock"
    target.write_text("")
    os.chmod(target, 0o666)

    async def fake_startup(self: Any, sockets: Any = None) -> None:
        return None

    async def app(scope: Any, receive: Any, send: Any) -> None:
        return None

    monkeypatch.setattr(uvicorn.Server, "startup", fake_startup)
    server = OwnerOnlyUnixServer(uvicorn.Config(app, uds=str(target), lifespan="off"))
    asyncio.run(server.startup())
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600


@pytest.fixture
def short_dir():
    path = Path(tempfile.mkdtemp(prefix="gw-", dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.mark.parametrize(
    "server",
    [
        {"socket_path": "/tmp/x.sock", "host": "127.0.0.1", "port": 9000},
        {"host": "0.0.0.0", "port": 9000},
        {"host": "::1", "port": 9000},
        {"host": "localhost", "port": 9000},
        {"host": "127.0.0.2", "port": 9000},
        {"port": 9000},
        {},
        {"socket_path": "relative.sock"},
        {"socket_path": "/tmp/" + "x" * 120 + ".sock"},
    ],
)
def test_unsafe_or_ambiguous_listener_refused(server: dict) -> None:
    with pytest.raises(ConfigError):
        parse_config(gateway_config_dict(server=server))


def test_socket_directory_must_be_private(short_dir: Path) -> None:
    sock_dir = short_dir / "run"
    sock_dir.mkdir(mode=0o755)
    os.chmod(sock_dir, 0o755)
    config = toy_config(server={"socket_path": str(sock_dir / "gw.sock")})
    with pytest.raises(ConfigError, match="mode 0700"):
        make_server(config, **FAST_SUPERVISOR)


def test_existing_regular_file_at_socket_path_is_refused(short_dir: Path) -> None:
    sock_dir = short_dir / "run"
    sock_dir.mkdir(mode=0o700)
    (sock_dir / "gw.sock").write_text("not a socket")
    config = toy_config(server={"socket_path": str(sock_dir / "gw.sock")})
    with pytest.raises(ConfigError, match="not a socket"):
        make_server(config, **FAST_SUPERVISOR)


def test_socket_directory_created_private(short_dir: Path) -> None:
    sock_dir = short_dir / "run"
    config = toy_config(server={"socket_path": str(sock_dir / "gw.sock")})
    make_server(config, **FAST_SUPERVISOR)
    assert stat.S_IMODE(os.stat(sock_dir).st_mode) == 0o700


async def _raw_request(
    open_connection: Callable[[], Any],
    method: str,
    path: str,
    *,
    headers: tuple[str, ...] = (),
    body: bytes = b"",
) -> tuple[int, bytes]:
    reader, writer = await open_connection()
    lines = [
        f"{method} {path} HTTP/1.1",
        "Host: tools.praxia.systems",
        "Connection: close",
        f"Content-Length: {len(body)}",
        *headers,
    ]
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
    await writer.drain()
    data = await asyncio.wait_for(reader.read(), 15)
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    status = int(data.split(b" ", 2)[1])
    return status, data.partition(b"\r\n\r\n")[2]


@contextlib.asynccontextmanager
async def _running(server: Any) -> AsyncIterator[None]:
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


def test_unix_listener_serves_health_and_refuses_mcp(short_dir: Path) -> None:
    sock = short_dir / "run" / "gw.sock"
    config = toy_config(server={"socket_path": str(sock)})
    server, _gateway = make_server(config, **FAST_SUPERVISOR)

    async def open_uds() -> Any:
        return await asyncio.open_unix_connection(str(sock))

    async def scenario() -> None:
        async with _running(server):
            assert stat.S_ISSOCK(os.stat(sock).st_mode)
            status, body = await _raw_request(open_uds, "GET", "/health")
            assert status == 200
            assert b'"plugins"' in body

            status, body = await _raw_request(
                open_uds,
                "POST",
                "/mcp",
                headers=("Content-Type: application/json",),
                body=b"{}",
            )
            assert status == 401
            assert b"unauthorized" in body

    asyncio.run(scenario())


def test_authorized_mcp_initialize_over_unix_socket(short_dir: Path) -> None:
    """With an allowing hook (a test stand-in for Task 2), the MCP route answers over the socket."""
    sock = short_dir / "run" / "gw.sock"
    config = toy_config(server={"socket_path": str(sock)})

    async def allow(_scope: Any) -> bool:
        return True

    server, _gateway = make_server(config, authorize=allow, **FAST_SUPERVISOR)

    async def open_uds() -> Any:
        return await asyncio.open_unix_connection(str(sock))

    initialize = (
        b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18",'
        b'"capabilities":{},"clientInfo":{"name":"t","version":"0"}}}'
    )

    async def scenario() -> None:
        async with _running(server):
            status, body = await _raw_request(
                open_uds,
                "POST",
                "/mcp",
                headers=(
                    "Content-Type: application/json",
                    "Accept: application/json, text/event-stream",
                ),
                body=initialize,
            )
            assert status == 200
            assert b"cisternal-gateway" in body

    asyncio.run(scenario())


def test_tcp_listener_binds_loopback_only() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = toy_config(server={"host": "127.0.0.1", "port": port})
    server, _gateway = make_server(config, **FAST_SUPERVISOR)

    async def open_tcp() -> Any:
        return await asyncio.open_connection("127.0.0.1", port)

    async def scenario() -> None:
        async with _running(server):
            status, body = await _raw_request(open_tcp, "GET", "/health")
            assert status == 200
            assert b'"plugins"' in body

    asyncio.run(scenario())


def test_authorized_mcp_initialize_over_loopback_tcp() -> None:
    """The MCP route answers over TCP with the production Host header, once authorized.

    This guards against a Host check that would reject tools.praxia.systems on a loopback bind.
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = toy_config(server={"host": "127.0.0.1", "port": port})

    async def allow(_scope: Any) -> bool:
        return True

    server, _gateway = make_server(config, authorize=allow, **FAST_SUPERVISOR)

    async def open_tcp() -> Any:
        return await asyncio.open_connection("127.0.0.1", port)

    initialize = (
        b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18",'
        b'"capabilities":{},"clientInfo":{"name":"t","version":"0"}}}'
    )

    async def scenario() -> None:
        async with _running(server):
            status, body = await _raw_request(
                open_tcp,
                "POST",
                "/mcp",
                headers=(
                    "Content-Type: application/json",
                    "Accept: application/json, text/event-stream",
                ),
                body=initialize,
            )
            assert status == 200, body[:200]
            assert b"cisternal-gateway" in body

    asyncio.run(scenario())
