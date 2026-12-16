"""Shared helpers for the gateway tests: a toy plugin config and fast supervisor timings."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from cisternal.gateway.config import GatewayConfig, parse_config

TOY_SERVER = Path(__file__).parent / "fixtures" / "toy_server.py"

# Short backoff and poll so restart tests finish in well under a second.
FAST_SUPERVISOR = {
    "backoff_initial": 0.05,
    "backoff_max": 0.4,
    "poll_interval": 0.02,
    "stable_after": 3600.0,
}

ECHO_ARGS: dict[str, Any] = {
    "remote": {"type": "string", "remote": True, "required": True},
    "slurm_id": {"type": "string", "pattern": r"^[0-9]{1,10}$", "required": True},
    "include_tasks": {"type": "boolean"},
}


def toy_plugin(
    tools: list[dict[str, Any]] | None = None, env: dict[str, str] | None = None
) -> dict:
    """A ``toy`` plugin table. The default allowlist serves everything except danger_touch."""
    if tools is None:
        tools = [
            {"name": "safe_ping", "risk": "read"},
            {"name": "cwd_report", "risk": "read"},
            {
                "name": "env_has",
                "risk": "read",
                "args": {"name": {"type": "string", "required": True}},
            },
            {
                "name": "env_value",
                "risk": "read",
                "args": {"name": {"type": "string", "required": True}},
            },
            {"name": "crash", "risk": "read"},
            {"name": "echo", "risk": "cluster_read", "args": ECHO_ARGS},
        ]
    return {
        "name": "toy",
        "command": sys.executable,
        "args": [str(TOY_SERVER)],
        "env": env or {},
        "tools": tools,
    }


def gateway_config_dict(
    plugins: list[dict[str, Any]] | None = None,
    *,
    remotes: list[str] | None = None,
    server: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "server": server if server is not None else {"host": "127.0.0.1", "port": 8765},
        "remotes": remotes if remotes is not None else ["engaging"],
        "plugins": plugins if plugins is not None else [toy_plugin()],
    }


def toy_config(**kwargs: Any) -> GatewayConfig:
    return parse_config(gateway_config_dict(**kwargs))
