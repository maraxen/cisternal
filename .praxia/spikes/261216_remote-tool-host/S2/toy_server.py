"""Toy stdio MCP server for S2: one harmless tool, one tool with an observable side effect."""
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


if __name__ == "__main__":
    mcp.run()
