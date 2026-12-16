"""S2 probe: FastMCP gateway proxies a stdio child under a namespace and enforces an allowlist.

No network: the child is a local stdio process and the client is in-memory.
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

from fastmcp import Client, FastMCP
from fastmcp.server import create_proxy
from fastmcp.server.transforms.visibility import Visibility

HERE = Path(__file__).resolve().parent


async def main() -> None:
    marker = Path(tempfile.mkdtemp()) / "danger_ran"
    os.environ["S2_MARKER"] = str(marker)
    child = create_proxy(
        {"mcpServers": {"toy": {"command": sys.executable, "args": [str(HERE / "toy_server.py")],
                                "env": {"S2_MARKER": str(marker)}}}}
    )
    gateway = FastMCP("gateway")
    gateway.mount(child, namespace="toy")
    gateway.add_transform(Visibility(False, match_all=True))
    gateway.add_transform(Visibility(True, names={"toy_safe_ping"}))

    async with Client(gateway) as c:
        names = sorted(t.name for t in await c.list_tools())
        print(f"gateway_tools={names}")
        r = await c.call_tool("toy_safe_ping", {})
        print(f"safe_ping_result={r.data!r}")
        try:
            await c.call_tool("toy_danger_touch", {})
            print("danger_call=accepted")
        except Exception as e:  # noqa: BLE001
            print(f"danger_call=refused {type(e).__name__}: {str(e)[:120]}")
    print(f"danger_marker_exists={marker.exists()}")

    from myxcel.mcp_server import mcp as myxcel_mcp

    async with Client(myxcel_mcp) as c:
        mx = {t.name for t in await c.list_tools()}
    wanted = ["job_status", "list_jobs", "job_logs", "tail_job_log", "maintenance_schedule",
              "socket_status", "socket_status_tool", "reconnect", "submit_job", "list_presets"]
    for w in wanted:
        print(f"myxcel_has[{w}]={w in mx}")
    print(f"myxcel_tool_count={len(mx)}")


asyncio.run(main())
