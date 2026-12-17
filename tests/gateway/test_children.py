"""FR-3: child stdio servers run in an empty working directory with only their configured env,
and FR-7: a child that exits is restarted with backoff, and its tools answer plugin_unavailable
while it is down."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from pathlib import Path

import anyio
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
    started: list[asyncio.Task] = []

    async def fake_connect(transport, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            # As StdioTransport does, publish the connection task (which stands in for the started
            # child) before waiting for readiness. It runs until disconnect() sets the stop event.
            started.append(asyncio.create_task(transport._stop_event.wait()))
            transport._connect_task = started[0]
            await asyncio.Event().wait()  # hang until the spawn is cancelled
        # A live child is one whose connection task is still running, as in StdioTransport.
        transport._connect_task = asyncio.create_task(transport._stop_event.wait())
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

        assert started[0].done(), "the started child's connection task is stopped"
        assert not supervisor.is_alive()
        assert supervisor.transport._connect_task is None
        assert supervisor.state == "exited", "a cancelled spawn is recorded as a failed one"
        assert supervisor.status()["state"] != "running"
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


def test_reaping_a_live_real_child_stops_the_process(tmp_path: Path) -> None:
    # A real child that never exits on its own. The reap path a cancelled spawn takes must stop
    # the process and leave the transport ready for a fresh connect. The window in which a cancel
    # lands while the child is starting is too narrow to hit reliably with a real process, so the
    # test starts the child and then reaps it through the same helper the cancel handler calls.
    pid_file = tmp_path / "child.pid"
    script = f"import os, pathlib, time; pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(600)"
    supervisor = ChildSupervisor(
        "toy",
        sys.executable,
        ["-c", script],
        {},
        workdir=tmp_path,
        clock=lambda: 0.0,
        poll_interval=0.01,
    )

    async def scenario() -> int:
        await supervisor.transport.connect()
        assert supervisor.is_alive()
        await _wait_for(pid_file.exists, timeout=10)
        pid = int(pid_file.read_text())
        try:
            await supervisor._reap_started_child()
            assert not supervisor.is_alive()
            assert supervisor.transport._connect_task is None
        except BaseException:
            os.kill(pid, signal.SIGKILL)
            raise
        return pid

    pid = asyncio.run(scenario())
    assert not _process_exists(pid), "the child the transport started is stopped"


def _install_slow_stop(
    monkeypatch: pytest.MonkeyPatch, entered: asyncio.Event, release: asyncio.Event
) -> list[dict]:
    """Stand-in connect whose first child takes time to stop after it is cancelled.

    ``entered`` is set when the child sees its cancel; the child then waits for ``release``, as a
    child that is slow to exit would. The first spawn hangs until it is cancelled.
    """
    calls: list[dict] = []

    async def fake_connect(transport, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:

            async def child() -> None:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    entered.set()
                    await release.wait()
                    raise

            transport._connect_task = asyncio.create_task(child())
            await asyncio.Event().wait()
        transport._connect_task = asyncio.create_task(transport._stop_event.wait())
        return "session"

    monkeypatch.setattr(StdioTransport, "connect", fake_connect)
    return calls


def _slow_stop_supervisor(tmp_path: Path) -> ChildSupervisor:
    return ChildSupervisor("toy", "python", [], {}, workdir=tmp_path, clock=lambda: 0.0)


def _assert_child_reaped(supervisor: ChildSupervisor) -> None:
    assert supervisor.transport._connect_task is None, "the reap finished and forgot the child"
    assert not supervisor.is_alive()
    assert not supervisor._lock.locked(), "the supervisor lock is released after the reap"


def test_second_cancel_during_reap_still_stops_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Cancelled once, the spawn reaps the child; cancelled again while that reap waits, the reap
    # must still finish before the original CancelledError propagates.
    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        calls = _install_slow_stop(monkeypatch, entered, release)
        supervisor = _slow_stop_supervisor(tmp_path)
        spawn = asyncio.create_task(supervisor.transport.connect(transport_options={"timeout": 1}))
        await _wait_for(lambda: len(calls) == 1, timeout=5)

        spawn.cancel()
        await _wait_for(entered.is_set, timeout=5)  # the reap is under way
        spawn.cancel()  # second cancel lands while the reap waits on the child
        await asyncio.sleep(0.05)
        assert not spawn.done(), "a second cancel does not end the reap early"
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await spawn
        _assert_child_reaped(supervisor)
        assert supervisor.state == "exited"

    asyncio.run(scenario())


def test_anyio_cancel_during_reap_still_stops_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The same, with the first cancel and the re-delivered cancel coming from an anyio scope, as
    # mcp's request task groups deliver a client disconnect.
    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        calls = _install_slow_stop(monkeypatch, entered, release)
        supervisor = _slow_stop_supervisor(tmp_path)
        spawn_scope = anyio.CancelScope()

        async def spawn_body() -> None:
            with spawn_scope:
                await supervisor.transport.connect(transport_options={"timeout": 1})

        async with anyio.create_task_group() as tg:
            tg.start_soon(spawn_body)
            await _wait_for(lambda: len(calls) == 1, timeout=5)
            spawn_scope.cancel()
            await _wait_for(entered.is_set, timeout=5)
            await asyncio.sleep(0.05)
            release.set()

        _assert_child_reaped(supervisor)
        assert supervisor.state == "exited"

    asyncio.run(scenario())


def test_timeout_with_second_cancel_during_reap_still_stops_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Documents the exception that surfaces. The timeout cancels the spawn once and the reap then
    # runs to completion. A second cancel from outside is absorbed during the reap, and the
    # timeout's count is restored, so asyncio.timeout still converts the cancel into TimeoutError.
    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        calls = _install_slow_stop(monkeypatch, entered, release)
        supervisor = _slow_stop_supervisor(tmp_path)

        async def spawn_body() -> None:
            async with asyncio.timeout(0.2):
                await supervisor.transport.connect(transport_options={"timeout": 1})

        spawn = asyncio.create_task(spawn_body())
        await _wait_for(lambda: len(calls) == 1, timeout=5)
        await _wait_for(entered.is_set, timeout=5)  # the timeout fired and the reap started
        spawn.cancel()  # second cancel lands during the reap
        await asyncio.sleep(0.05)
        release.set()

        with pytest.raises(TimeoutError):
            await spawn
        _assert_child_reaped(supervisor)
        assert supervisor.state == "exited"

    asyncio.run(scenario())


def _process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers kill(0) but has already exited; it does not count as running.
    try:
        return Path(f"/proc/{pid}/stat").read_text().split(") ")[1][0] != "Z"
    except FileNotFoundError:
        return False


async def _wait_for(predicate, timeout: float) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.02)
