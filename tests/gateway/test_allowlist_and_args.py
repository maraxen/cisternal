"""FR-4: allowlist, argument schemas, built-in deny list and load-time refusals.

Spike S2 becomes the first test here: the gateway lists only the served tool, and a call to an
unserved tool is refused before the child runs it (the child's marker file must not appear).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from cisternal.gateway.config import ConfigError
from cisternal.gateway.server import Gateway
from tests.gateway.helpers import FAST_SUPERVISOR, gateway_config_dict, toy_config, toy_plugin

SERVED = {
    "toy_safe_ping",
    "toy_cwd_report",
    "toy_env_has",
    "toy_env_value",
    "toy_crash",
    "toy_echo",
}


def _error_payload(exc: BaseException) -> dict:
    """The gateway puts its structured error JSON inside the ToolError message."""
    text = str(exc)
    start = text.find("{")
    assert start >= 0, f"no structured error in {text!r}"
    return json.loads(text[start:])


def test_s2_only_served_tool_is_listed_and_danger_never_runs(tmp_path: Path) -> None:
    marker = tmp_path / "danger_ran"
    config = toy_config(
        plugins=[toy_plugin(env={"S2_MARKER": str(marker)})],
    )

    async def scenario() -> None:
        gateway = Gateway(config, **FAST_SUPERVISOR)
        async with gateway.running(), Client(gateway.mcp) as client:
            names = {tool.name for tool in await client.list_tools()}
            assert names == SERVED
            assert "toy_danger_touch" not in names

            with pytest.raises(ToolError, match="Unknown tool: 'toy_danger_touch'"):
                await client.call_tool("toy_danger_touch", {})
            assert not marker.exists()

            result = await client.call_tool("toy_safe_ping", {})
            assert result.data == "pong"

    asyncio.run(scenario())


def test_unknown_argument_refused_and_child_never_spawned() -> None:
    config = toy_config()

    async def scenario() -> None:
        gateway = Gateway(config, **FAST_SUPERVISOR)
        async with gateway.running(), Client(gateway.mcp) as client:
            with pytest.raises(ToolError) as info:
                await client.call_tool(
                    "toy_echo", {"remote": "engaging", "slurm_id": "12", "shell": "rm"}
                )
            payload = _error_payload(info.value)
            assert payload == {
                "argument": "shell",
                "error": "bad_argument",
                "reason": "unknown argument",
                "tool": "toy_echo",
            }

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "slurm_id",
    ["123_4", "1_000", " 12", "123\n", "12345678901", "", "0x1f"],
)
def test_refused_slurm_ids(slurm_id: str) -> None:
    config = toy_config()

    async def scenario() -> None:
        gateway = Gateway(config, **FAST_SUPERVISOR)
        async with gateway.running(), Client(gateway.mcp) as client:
            with pytest.raises(ToolError) as info:
                await client.call_tool("toy_echo", {"remote": "engaging", "slurm_id": slurm_id})
            payload = _error_payload(info.value)
            assert payload["error"] == "bad_argument"
            assert payload["argument"] == "slurm_id"

    asyncio.run(scenario())


def test_valid_slurm_id_reaches_child() -> None:
    config = toy_config()

    async def scenario() -> None:
        gateway = Gateway(config, **FAST_SUPERVISOR)
        async with gateway.running(), Client(gateway.mcp) as client:
            result = await client.call_tool(
                "toy_echo", {"remote": "engaging", "slurm_id": "12345", "include_tasks": True}
            )
            assert result.data == {
                "remote": "engaging",
                "slurm_id": "12345",
                "include_tasks": True,
            }

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "arguments, argument",
    [
        ({"remote": "other", "slurm_id": "12"}, "remote"),
        ({"remote": "engaging", "slurm_id": 12}, "slurm_id"),
        ({"remote": "engaging", "slurm_id": "12", "include_tasks": "true"}, "include_tasks"),
        ({"remote": "engaging", "slurm_id": "12", "include_tasks": 1}, "include_tasks"),
        ({"slurm_id": "12"}, "remote"),
        ({"remote": "engaging"}, "slurm_id"),
    ],
)
def test_bad_argument_types_and_missing_required(arguments: dict, argument: str) -> None:
    config = toy_config()

    async def scenario() -> None:
        gateway = Gateway(config, **FAST_SUPERVISOR)
        async with gateway.running(), Client(gateway.mcp) as client:
            with pytest.raises(ToolError) as info:
                await client.call_tool("toy_echo", arguments)
            payload = _error_payload(info.value)
            assert payload["error"] == "bad_argument"
            assert payload["argument"] == argument

    asyncio.run(scenario())


def test_bool_is_not_an_integer_argument() -> None:
    from cisternal.gateway.args import ArgumentRefused, check_arguments
    from cisternal.gateway.config import ArgSpec

    specs = {"count": ArgSpec(name="count", type="integer")}
    with pytest.raises(ArgumentRefused):
        check_arguments(specs, {"count": True}, ["engaging"])
    check_arguments(specs, {"count": 3}, ["engaging"])


@pytest.mark.parametrize("name", ["reconnect", "mount_project", "cancel_job", "register_job"])
def test_deny_listed_name_refused_at_load(name: str) -> None:
    with pytest.raises(ConfigError, match="deny-listed"):
        toy_config(plugins=[toy_plugin(tools=[{"name": name, "risk": "read"}])])


@pytest.mark.parametrize("name", ["rsync_push", "rsync_pull", "warmify_all", "snapshot_now"])
def test_deny_listed_glob_refused_at_load(name: str) -> None:
    with pytest.raises(ConfigError, match="deny-listed"):
        toy_config(plugins=[toy_plugin(tools=[{"name": name, "risk": "read"}])])


def test_write_risk_refused_at_load() -> None:
    with pytest.raises(ConfigError, match="above the phase-1 limit"):
        toy_config(plugins=[toy_plugin(tools=[{"name": "job_info", "risk": "write"}])])


def test_unknown_risk_class_refused_at_load() -> None:
    with pytest.raises(ConfigError, match="unknown risk class"):
        toy_config(plugins=[toy_plugin(tools=[{"name": "job_info", "risk": "frobnicate"}])])


def test_remote_argument_needs_configured_remotes() -> None:
    plugin = toy_plugin(
        tools=[
            {
                "name": "queue",
                "risk": "cluster_read",
                "args": {"remote": {"type": "string", "remote": True}},
            }
        ]
    )
    with pytest.raises(ConfigError, match="remote needs string type and remotes"):
        toy_config(plugins=[plugin], remotes=[])


def test_plugin_name_with_underscore_refused() -> None:
    plugin = toy_plugin()
    plugin["name"] = "my_tool"
    with pytest.raises(ConfigError, match="plugin name"):
        toy_config(plugins=[plugin])


def test_pattern_uses_full_match_not_trailing_newline() -> None:
    from cisternal.gateway.args import ArgumentRefused, check_arguments
    from cisternal.gateway.config import ArgSpec
    import re

    spec = {
        "slurm_id": ArgSpec(name="slurm_id", type="string", pattern=re.compile(r"^[0-9]{1,10}$"))
    }
    with pytest.raises(ArgumentRefused):
        check_arguments(spec, {"slurm_id": "123\n"}, [])


def test_config_round_trip_for_served_names() -> None:
    config = toy_config()
    assert set(config.served_names()) == SERVED
    assert gateway_config_dict()["remotes"] == ["engaging"]
