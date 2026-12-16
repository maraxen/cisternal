"""Toy stdio MCP server for the gateway tests. It stands in for a real plugin (C12).

Tools:
- safe_ping: harmless, served by the test allowlist.
- danger_touch: writes a marker file named by S2_MARKER. Never served; the test proves the
  gateway refuses it before this runs.
- crash: exits the process, to exercise child restart.
- cwd_report: returns the working directory and whether it is empty.
- env_has: reports whether a named environment variable is set in the child.
- echo: returns its validated arguments, so the tests can see what the child received.
"""

import os
from pathlib import Path

from fastmcp import FastMCP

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
def echo(remote: str, slurm_id: str, include_tasks: bool = False) -> dict:
    return {"remote": remote, "slurm_id": slurm_id, "include_tasks": include_tasks}


if __name__ == "__main__":
    mcp.run()
