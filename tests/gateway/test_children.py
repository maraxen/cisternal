"""FR-3: child stdio servers run in an empty working directory with only their configured env,
and FR-7: a child that exits is restarted with backoff, and its tools answer plugin_unavailable
while it is down."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError

from cisternal.gateway.children import ChildSupervisor, PluginUnavailable, cancel_task
from cisternal.gateway.server import Gateway
from tests.gateway.helpers import FAST_SUPERVISOR, toy_config, toy_plugin


def _error_payload(exc: BaseException) -> dict:
    text = str(exc)
    return json.loads(text[text.find("{") :])


def test_child_starts_in_empty_workdir_owned_by_gateway(tmp_path: Path) -> None:
    config = toy_config()

    async def scenario() -> None:
        gateway = Gateway(config, **FAST_SUPERVISOR)
        async with gateway.running(), Client(gateway.mcp) as client:
            report = (await client.call_tool("toy_cwd_report", {})).data
            assert report["empty"] is True
            assert Path(report["cwd"]).resolve() == gateway.supervisors["toy"].workdir.resolve()
        workdir = gateway.supervisors["toy"].workdir
        assert not workdir.exists(), "stop() removes the workdir the supervisor created"

    asyncio.run(scenario())


def test_child_env_is_only_the_configured_extras(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_TEST_SECRET", "must-not-leak")
    config = toy_config(plugins=[toy_plugin(env={"TOY_EXTRA": "1"})])

    async def scenario() -> None:
        gateway = Gateway(config, **FAST_SUPERVISOR)
        async with gateway.running(), Client(gateway.mcp) as client:
            leaked = (await client.call_tool("toy_env_has", {"name": "GATEWAY_TEST_SECRET"})).data
            extra = (await client.call_tool("toy_env_has", {"name": "TOY_EXTRA"})).data
            assert leaked is False
            assert extra is True

    asyncio.run(scenario())


def test_child_inherits_the_gateway_path(monkeypatch: pytest.MonkeyPatch) -> None:
    # The myxcel child is started by name, so it must see the gateway's PATH. The systemd unit
    # sets PATH to include ~/.local/bin; this shows the child gets that value, not a default.
    monkeypatch.setenv("PATH", "/gateway-test/bin:/usr/bin:/bin")
    config = toy_config()

    async def scenario() -> None:
        gateway = Gateway(config, **FAST_SUPERVISOR)
        async with gateway.running(), Client(gateway.mcp) as client:
            seen = (await client.call_tool("toy_env_value", {"name": "PATH"})).data
            assert seen == "/gateway-test/bin:/usr/bin:/bin"

    asyncio.run(scenario())


def test_crash_then_backoff_then_restart() -> None:
    # A longer first backoff makes the "down" window observable.
    options = {**FAST_SUPERVISOR, "backoff_initial": 0.5}
    config = toy_config()

    async def scenario() -> None:
        gateway = Gateway(config, **options)
        supervisor = gateway.supervisors["toy"]
        async with gateway.running(), Client(gateway.mcp) as client:
            assert (await client.call_tool("toy_safe_ping", {})).data == "pong"

            with pytest.raises(ToolError):
                await client.call_tool("toy_crash", {})

            await _wait_for(lambda: supervisor.state == "exited", timeout=5)
            assert supervisor.status()["retry_after_s"] >= 1

            with pytest.raises(ToolError) as info:
                await client.call_tool("toy_safe_ping", {})
            payload = _error_payload(info.value)
            assert payload["error"] == "plugin_unavailable"
            assert payload["plugin"] == "toy"
            assert payload["retry_after_s"] >= 1

            # Listing during backoff must not raise: the down plugin's tools are left out.
            names = {tool.name for tool in await client.list_tools()}
            assert "toy_safe_ping" not in names

            await _wait_for(lambda: supervisor.is_alive(), timeout=5)
            assert (await client.call_tool("toy_safe_ping", {})).data == "pong"
            assert supervisor.state == "running"

    asyncio.run(scenario())


def test_backoff_doubles_from_one_second_to_cap(tmp_path: Path) -> None:
    now = [0.0]
    supervisor = ChildSupervisor(
        "toy",
        "python",
        [],
        {},
        workdir=tmp_path,
        clock=lambda: now[0],
    )
    seen = []
    for _ in range(11):
        supervisor._spawn_failed()
        seen.append(supervisor.retry_after_s())
        now[0] += seen[-1]
    assert seen == [1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 300]


def test_cancelled_spawn_backs_off_then_supervise_restarts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # A start-up cancelled mid-connect must not leave the child in "starting": it gets the same
    # backoff as a failed spawn, and the supervisor restarts it once that backoff has elapsed.
    calls: list[dict] = []

    async def fake_connect(transport, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            await asyncio.Event().wait()  # hang until the spawn is cancelled
        # A live child is one whose connection task is still running, as in StdioTransport.
        transport._connect_task = asyncio.create_task(asyncio.Event().wait())
        return "session"

    monkeypatch.setattr(StdioTransport, "connect", fake_connect)
    now = [0.0]
    supervisor = ChildSupervisor(
        "toy",
        "python",
        [],
        {},
        workdir=tmp_path,
        clock=lambda: now[0],
        poll_interval=0.01,
    )

    async def scenario() -> None:
        options = {"timeout": 1}
        spawn = asyncio.create_task(supervisor.transport.connect(transport_options=options))
        await _wait_for(lambda: len(calls) == 1, timeout=5)
        assert supervisor.state == "starting"

        spawn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await spawn

        assert supervisor.state == "exited", "a cancelled spawn is recorded as a failed one"
        assert supervisor.retry_after_s() == 1
        with pytest.raises(PluginUnavailable):
            supervisor.gate()

        now[0] = 1.0  # backoff elapsed
        monitor = asyncio.create_task(supervisor.supervise())
        try:
            await _wait_for(lambda: supervisor.state == "running", timeout=5)
        finally:
            await cancel_task(monitor)
        assert len(calls) == 2
        assert calls[1]["transport_options"] == options
        await cancel_task(supervisor.transport._connect_task)

    asyncio.run(scenario())


async def _wait_for(predicate, timeout: float) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.02)
