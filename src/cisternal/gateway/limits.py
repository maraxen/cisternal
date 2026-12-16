"""Concurrency caps for tool calls (FR-6): no queueing, a refusal returns at once.

Limits: at most ``max_in_flight`` calls in flight in total, and at most
``cluster_read_per_plugin`` calls of risk class ``cluster_read`` in flight per plugin. Only the
``cluster_read`` class is capped per plugin; ``read`` calls count toward the total alone.

A slot is taken with no ``await`` before it, so the check and the increment are one step on the
event loop. The slot is released in a ``finally`` of the context manager, so an exception or a
cancelled call never leaks one.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator

# Seconds a client should wait before retrying a refused call. One second is the smallest whole
# value a client can act on; a call slot frees as soon as a running call finishes, which is
# normally sooner than a human-scale retry.
RETRY_AFTER_S = 1

CLUSTER_READ = "cluster_read"


class RateLimited(Exception):
    """A call was refused because a limit is full. ``scope`` is ``total`` or ``cluster_read``."""

    def __init__(self, scope: str, retry_after_s: int = RETRY_AFTER_S) -> None:
        super().__init__(f"rate limited ({scope})")
        self.scope = scope
        self.retry_after_s = retry_after_s


class ConcurrencyLimiter:
    def __init__(self, max_in_flight: int, cluster_read_per_plugin: int) -> None:
        self.max_in_flight = max_in_flight
        self.cluster_read_per_plugin = cluster_read_per_plugin
        self._in_flight = 0
        self._cluster_in_flight: dict[str, int] = {}

    @property
    def in_flight(self) -> int:
        return self._in_flight

    def cluster_in_flight(self, plugin: str) -> int:
        return self._cluster_in_flight.get(plugin, 0)

    @contextlib.contextmanager
    def slot(self, plugin: str, risk: str) -> Iterator[None]:
        """Hold one slot for the block. Raises ``RateLimited`` at once when a limit is full."""
        if self._in_flight >= self.max_in_flight:
            raise RateLimited("total")
        is_cluster = risk == CLUSTER_READ
        if is_cluster and self.cluster_in_flight(plugin) >= self.cluster_read_per_plugin:
            raise RateLimited("cluster_read")
        self._in_flight += 1
        if is_cluster:
            self._cluster_in_flight[plugin] = self.cluster_in_flight(plugin) + 1
        try:
            yield
        finally:
            self._in_flight -= 1
            if is_cluster:
                remaining = self.cluster_in_flight(plugin) - 1
                if remaining:
                    self._cluster_in_flight[plugin] = remaining
                else:
                    self._cluster_in_flight.pop(plugin, None)
