"""FR-6: concurrency limits. At most 4 calls in flight, at most 1 cluster_read per plugin.

A refused call returns at once with ``rate_limited`` and ``retry_after_s``; it never queues.
A slot is released in a ``finally``, so a failing call never leaks one.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from cisternal.gateway.audit import AuditLog
from cisternal.gateway.config import ConfigError, parse_config
from cisternal.gateway.limits import RETRY_AFTER_S, ConcurrencyLimiter, RateLimited
from cisternal.gateway.server import Gateway
from tests.gateway.helpers import FAST_SUPERVISOR, gateway_config_dict, toy_plugin
from tests.gateway.test_audit import TOOLS


def _gateway(
    tmp_path: Path, env: dict[str, str] | None = None, limits: dict | None = None
) -> tuple[Gateway, Path]:
    data = gateway_config_dict(
        plugins=[toy_plugin(tools=TOOLS, env=env or {"S2_SLOW_SECONDS": "0.5"})]
    )
    if limits is not None:
        data["limits"] = limits
    log_path = tmp_path / "audit.jsonl"
    gateway = Gateway(parse_config(data), audit=AuditLog(log_path), **FAST_SUPERVISOR)
    return gateway, log_path


def _error_payload(exc: BaseException) -> dict[str, Any]:
    text = str(exc)
    return json.loads(text[text.find("{") :])


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_fifth_concurrent_call_is_refused_at_once(tmp_path: Path) -> None:
    gateway, log_path = _gateway(tmp_path)

    async def scenario() -> tuple[list[Any], list[BaseException | None]]:
        async with gateway.running(), Client(gateway.mcp) as client:
            calls = [client.call_tool("toy_slow", {}) for _ in range(5)]
            results = await asyncio.gather(*calls, return_exceptions=True)
        return [r for r in results if not isinstance(r, BaseException)], [
            r if isinstance(r, BaseException) else None for r in results
        ]

    ok, raw = asyncio.run(scenario())
    refused = [exc for exc in raw if exc is not None]
    assert len(ok) == 4
    assert len(refused) == 1
    payload = _error_payload(refused[0])
    assert payload["error"] == "rate_limited"
    assert payload["limit"] == "total"
    assert payload["retry_after_s"] == RETRY_AFTER_S

    refusals = [line for line in _lines(log_path) if line["outcome"] == "refused"]
    assert len(refusals) == 1
    assert refusals[0]["error"] == "rate_limited"
    assert refusals[0]["tool"] == "toy_slow"


def test_second_cluster_read_on_same_plugin_is_refused_while_read_passes(tmp_path: Path) -> None:
    gateway, log_path = _gateway(tmp_path)

    async def scenario() -> list[Any]:
        async with gateway.running(), Client(gateway.mcp) as client:
            return await asyncio.gather(
                client.call_tool("toy_slow_cluster", {"remote": "engaging", "slurm_id": "1"}),
                client.call_tool("toy_slow_cluster", {"remote": "engaging", "slurm_id": "2"}),
                client.call_tool("toy_slow", {}),
                return_exceptions=True,
            )

    first, second, read = asyncio.run(scenario())
    assert not isinstance(first, BaseException)
    assert isinstance(second, ToolError)
    assert _error_payload(second)["limit"] == "cluster_read"
    assert not isinstance(read, BaseException)
    assert read.data == "done"


def test_cluster_read_limit_is_per_plugin_setting_is_respected(tmp_path: Path) -> None:
    gateway, _ = _gateway(tmp_path, limits={"cluster_read_per_plugin": 2, "max_in_flight": 4})
    limiter = gateway.limiter
    with limiter.slot("toy", "cluster_read"), limiter.slot("toy", "cluster_read"):
        with pytest.raises(RateLimited) as info:
            with limiter.slot("toy", "cluster_read"):
                pass
        assert info.value.scope == "cluster_read"


def test_slot_is_released_after_an_exception() -> None:
    limiter = ConcurrencyLimiter(max_in_flight=1, cluster_read_per_plugin=1)
    with pytest.raises(RuntimeError):
        with limiter.slot("toy", "cluster_read"):
            raise RuntimeError("child exploded")
    assert limiter.in_flight == 0
    assert limiter.cluster_in_flight("toy") == 0
    with limiter.slot("toy", "cluster_read"):  # the slot is free again
        assert limiter.in_flight == 1


def test_slot_is_released_after_a_cancelled_call() -> None:
    limiter = ConcurrencyLimiter(max_in_flight=1, cluster_read_per_plugin=1)

    async def held() -> None:
        with limiter.slot("toy", "cluster_read"):
            await asyncio.sleep(10)

    async def scenario() -> None:
        task = asyncio.create_task(held())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert limiter.in_flight == 0


def test_cancelled_call_writes_one_line_and_frees_its_slot(tmp_path: Path) -> None:
    """A client disconnect cancels the call: one child_failed/cancelled line, slot released."""
    gateway, log_path = _gateway(tmp_path, env={"S2_SLOW_SECONDS": "5"})

    async def wait_until(predicate: Any) -> None:
        for _ in range(500):
            if predicate():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("condition not reached")

    async def scenario() -> None:
        async with gateway.running(), Client(gateway.mcp) as client:
            task = asyncio.create_task(client.call_tool("toy_slow", {}))
            await wait_until(lambda: gateway.limiter.in_flight == 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await wait_until(lambda: gateway.limiter.in_flight == 0)
            await wait_until(lambda: log_path.exists() and log_path.read_text().strip() != "")

    asyncio.run(scenario())
    lines = _lines(log_path)
    assert len(lines) == 1
    assert lines[0]["outcome"] == "child_failed"
    assert lines[0]["error"] == "cancelled"
    assert lines[0]["tool"] == "toy_slow"
    assert gateway.limiter.in_flight == 0


def test_failing_child_call_does_not_leak_a_slot(tmp_path: Path) -> None:
    gateway, _ = _gateway(tmp_path)

    async def scenario() -> None:
        async with gateway.running(), Client(gateway.mcp) as client:
            with pytest.raises(Exception):
                await client.call_tool("toy_crash", {})
            assert gateway.limiter.in_flight == 0
            # The crashed child sits in its 50 ms backoff; wait until a respawn is allowed.
            for _ in range(100):
                try:
                    await client.call_tool("toy_safe_ping", {})
                    break
                except ToolError as exc:
                    assert "plugin_unavailable" in str(exc)
                    await asyncio.sleep(0.02)
            # Four slow calls still fit after the failure: no slot leaked.
            results = await asyncio.gather(
                *(client.call_tool("toy_slow", {}) for _ in range(4)),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            assert gateway.limiter.in_flight == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "limits",
    [
        {"max_in_flight": 0},
        {"max_in_flight": -1},
        {"max_in_flight": "4"},
        {"max_in_flight": True},
        {"cluster_read_per_plugin": 0},
        {"cluster_read_per_plugin": 1.5},
        {"unknown_key": 2},
        {"call_timeout_s": 0},
        {"call_timeout_s": "90"},
        {"call_timeout_s": True},
        {"call_timeout_s": 1.5},
    ],
)
def test_bad_limits_are_refused_at_load(limits: dict) -> None:
    data = gateway_config_dict()
    data["limits"] = limits
    with pytest.raises(ConfigError, match="limits"):
        parse_config(data)


def test_defaults_are_four_and_one() -> None:
    config = parse_config(gateway_config_dict())
    assert config.limits.max_in_flight == 4
    assert config.limits.cluster_read_per_plugin == 1


def test_default_call_timeout_is_ninety_seconds() -> None:
    assert parse_config(gateway_config_dict()).limits.call_timeout_s == 90


def test_child_call_that_hangs_times_out_with_a_structured_error(tmp_path: Path) -> None:
    # S2: a wedged child keeps its process alive, so only a timeout frees the slot.
    gateway, log_path = _gateway(
        tmp_path, env={"S2_SLOW_SECONDS": "5"}, limits={"call_timeout_s": 1}
    )

    async def scenario() -> None:
        async with gateway.running(), Client(gateway.mcp) as client:
            with pytest.raises(ToolError) as info:
                await client.call_tool("toy_slow", {})
            payload = _error_payload(info.value)
            assert payload["error"] == "timeout"
            assert payload["tool"] == "toy_slow"
            assert payload["retry_after_s"] >= 1

    asyncio.run(scenario())
    (line,) = _lines(log_path)
    assert (line["outcome"], line["error"]) == ("child_failed", "timeout")


def test_timed_out_call_frees_the_cluster_read_slot(tmp_path: Path) -> None:
    # The one cluster_read slot of the plugin must be free again after a timeout. A second
    # cluster_read call must reach the child (and time out too), not get rate_limited.
    gateway, log_path = _gateway(
        tmp_path, env={"S2_SLOW_SECONDS": "5"}, limits={"call_timeout_s": 1}
    )

    async def scenario() -> None:
        async with gateway.running(), Client(gateway.mcp) as client:
            for _ in range(2):
                with pytest.raises(ToolError) as info:
                    await client.call_tool(
                        "toy_slow_cluster", {"remote": "engaging", "slurm_id": "1"}
                    )
                assert _error_payload(info.value)["error"] == "timeout"

    asyncio.run(scenario())
    assert [line["error"] for line in _lines(log_path)] == ["timeout", "timeout"]
