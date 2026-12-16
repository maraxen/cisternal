"""S1: the gateway serves tools only. A child prompt or resource whose name matches a served tool
is neither listed nor readable through the gateway, and the middleware refuses it as well."""

from __future__ import annotations

import asyncio

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.shared.exceptions import MCPError

from cisternal.gateway.server import Gateway
from tests.gateway.helpers import FAST_SUPERVISOR, toy_config


def _gateway() -> Gateway:
    return Gateway(toy_config(), **FAST_SUPERVISOR)


def test_served_tool_still_works() -> None:
    async def scenario() -> None:
        gateway = _gateway()
        async with gateway.running(), Client(gateway.mcp) as client:
            assert (await client.call_tool("toy_safe_ping", {})).data == "pong"

    asyncio.run(scenario())


def test_prompt_sharing_a_served_tool_name_is_not_listed_or_fetched() -> None:
    async def scenario() -> None:
        gateway = _gateway()
        async with gateway.running(), Client(gateway.mcp) as client:
            prompts = await client.list_prompts()
            assert "toy_safe_ping" not in [prompt.name for prompt in prompts]
            with pytest.raises((ToolError, MCPError)):
                await client.get_prompt("toy_safe_ping")

    asyncio.run(scenario())


def test_resource_sharing_a_served_tool_name_is_not_listed_or_read() -> None:
    async def scenario() -> None:
        gateway = _gateway()
        async with gateway.running(), Client(gateway.mcp) as client:
            resources = await client.list_resources()
            assert "toy_safe_ping" not in [res.name for res in resources]
            assert [str(res.uri) for res in resources] == []
            for uri in ("toy://safe_ping", "toy://toy/safe_ping"):
                with pytest.raises((ToolError, MCPError)):
                    await client.read_resource(uri)

    asyncio.run(scenario())
