"""Toy stdio MCP server for the gateway tests. It stands in for a real plugin (C12).

Tools:
- safe_ping: harmless, served by the test allowlist.
- danger_touch: writes a marker file named by S2_MARKER. Never served; the test proves the
  gateway refuses it before this runs.
- crash: exits the process, to exercise child restart.
- cwd_report: returns the working directory and whether it is empty.
- env_has: reports whether a named environment variable is set in the child.
- echo: returns its validated arguments, so the tests can see what the child received.
- slow / slow_cluster: sleep for S2_SLOW_SECONDS (default 2), to hold a concurrency slot in the
  tests. slow_cluster has the cluster_read shape (remote, slurm_id).
- structured_error: returns a structured error object, as a child does for a missing job.
"""

import asyncio
import os
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

mcp = FastMCP("toy")


@mcp.tool()
def safe_ping() -> str:
    return "pong"


@mcp.tool()
def danger_touch() -> str:
    Path(os.environ["S2_MARKER"]).write_text("ran")
    return "touched"


@mcp.tool()
def crash() -> str:
    os._exit(7)


@mcp.tool()
def cwd_report() -> dict:
    cwd = Path.cwd()
    return {"cwd": str(cwd), "empty": not any(cwd.iterdir())}


@mcp.tool()
def env_has(name: str) -> bool:
    return name in os.environ


@mcp.tool()
def env_value(name: str) -> str | None:
    """Return a variable's value in the child, so a test can see what it inherited."""
    return os.environ.get(name)


@mcp.tool()
def echo(remote: str, slurm_id: str, include_tasks: bool = False) -> dict:
    return {"remote": remote, "slurm_id": slurm_id, "include_tasks": include_tasks}


@mcp.tool()
async def slow() -> str:
    await asyncio.sleep(float(os.environ.get("S2_SLOW_SECONDS", "2")))
    return "done"


@mcp.tool()
async def slow_cluster(remote: str, slurm_id: str) -> str:
    await asyncio.sleep(float(os.environ.get("S2_SLOW_SECONDS", "2")))
    return "done"


@mcp.tool()
def structured_error() -> dict:
    return {"error": "no_such_job", "detail": "job 1 is not known"}


@mcp.tool()
def raise_plain() -> str:
    """A plain exception: the child returns an error result with text, not a JSON object."""
    raise ValueError("plain failure in the child")


@mcp.tool()
def raise_coded() -> str:
    """A ToolError whose message carries a structured code, as a real plugin reports one."""
    raise ToolError('{"error": "cluster_auth_unavailable", "remote": "engaging"}')


# A prompt and a resource whose names match the served tool name (S1). A gateway that exposed
# them would hand the prompt or resource out under the served name. The resource is named with the
# prefixed served name, because that is the name Visibility compares.
@mcp.prompt(name="safe_ping")
def safe_ping_prompt() -> str:
    return "a prompt that shares a served tool's name"


@mcp.resource("toy://safe_ping", name="toy_safe_ping")
def safe_ping_resource() -> str:
    return "a resource that shares a served tool's name"


if __name__ == "__main__":
    mcp.run()
