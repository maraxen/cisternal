"""Capability probe: Per-consumer surface selection (spec §5.2, CH-2)."""

from __future__ import annotations

from cisternal.telemetry_setting import discover_all_registrations, discover_registration


def _has_v3_middleware() -> bool:
    """Check if FastMCP v3 middleware is available."""
    try:
        from fastmcp.server.middleware.middleware import Middleware  # noqa: F401

        return True
    except ImportError:
        return False


def discover_consumer_surfaces() -> dict[str, str]:
    """Build surface mapping dynamically from registered ``cisternal.telemetry_consumers`` EPs."""
    v3_ok = _has_v3_middleware()
    return {
        consumer: ("v3_middleware" if (reg.surface == "v3_middleware" and v3_ok) else "v2_decorator")
        for consumer, reg in discover_all_registrations().items()
    }


def surface_for(consumer: str) -> str:
    """Return the telemetry surface for *consumer* via its EP registration."""
    reg = discover_registration(consumer)
    if reg is None:
        return "v2_decorator"
    if reg.surface == "v3_middleware" and _has_v3_middleware():
        return "v3_middleware"
    return "v2_decorator"
