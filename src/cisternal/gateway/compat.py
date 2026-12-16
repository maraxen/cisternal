"""Start-up check for the private fastmcp and mcp members the gateway reads (S3). No fastmcp
import at module load: the probes import lazily, so ``import cisternal`` stays FastMCP-free.

The gateway reads a few private members of fastmcp and mcp. A release that renames one would
otherwise fail quietly: a dead child could look alive, for example. ``require_private_api`` runs
before the server starts and refuses to start, naming each member that is missing. The bounds are
the ``cisternal[gateway]`` extra in pyproject.toml.
"""

from __future__ import annotations

import inspect
import sys
from collections.abc import Callable, Sequence

from cisternal.gateway.config import ConfigError

GATEWAY_EXTRA_BOUNDS = "fastmcp>=4.0.10,<4.1 and mcp>=2.2.0,<2.3 (the cisternal[gateway] extra)"


def _stdio_transport_members() -> str | None:
    """children.py reads ``_connect_task`` and ``_is_session_dead`` on each child transport."""
    from fastmcp.client.transports.stdio import StdioTransport

    transport = StdioTransport(sys.executable, [])
    for name in ("_connect_task", "_is_session_dead"):
        if not hasattr(transport, name):
            return f"fastmcp StdioTransport.{name}"
    return None


def _dispatcher_closed_flag() -> str | None:
    """stdio.py reads ``_dispatcher._closed`` to tell a dead session from a live one."""
    from mcp.client.session import ClientSession
    from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher

    if "self._dispatcher" not in inspect.getsource(ClientSession):
        return "mcp ClientSession._dispatcher"
    if "self._closed" not in inspect.getsource(JSONRPCDispatcher.__init__):
        return "mcp JSONRPCDispatcher._closed"
    return None


PRIVATE_CHECKS: tuple[Callable[[], str | None], ...] = (
    _stdio_transport_members,
    _dispatcher_closed_flag,
)


def missing_private_members(
    checks: Sequence[Callable[[], str | None]] = PRIVATE_CHECKS,
) -> list[str]:
    """Each check returns the name of what it could not find, or None when all is present."""
    missing = []
    for check in checks:
        name = check()
        if name is not None:
            missing.append(name)
    return missing


def require_private_api(
    checks: Sequence[Callable[[], str | None]] = PRIVATE_CHECKS,
) -> None:
    """Raise ``ConfigError`` naming each missing private member. The gateway then does not start."""
    missing = missing_private_members(checks)
    if missing:
        raise ConfigError(
            "refusing to start: the installed fastmcp or mcp no longer has "
            f"{', '.join(missing)}. The gateway was checked against {GATEWAY_EXTRA_BOUNDS}; "
            "reinstall that extra, or update the gateway before using this version."
        )
