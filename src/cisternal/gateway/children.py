"""Supervised stdio child per plugin (FR-3, FR-7).

Each plugin's MCP server runs as one child process. The child starts in an empty working
directory and gets only its configured environment, merged over mcp's default environment.

``StdioTransport`` respawns a dead child lazily on the next ``connect`` and does not expose its
process handle. The supervisor subclasses it so every spawn passes the backoff gate, and it reads
two private members (``_connect_task`` and ``_is_session_dead``) to tell whether the child is
alive. Exit codes are not reachable without private mcp API, so ``status()`` reports
``exit_code`` as None.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from fastmcp.client.transports import StdioTransport

logger = logging.getLogger(__name__)

INITIAL_BACKOFF_S = 1.0
MAX_BACKOFF_S = 300.0
# A child that stays up this long resets the backoff to its initial value.
STABLE_AFTER_S = 60.0
POLL_INTERVAL_S = 1.0
# Upper bound on stopping a cancelled connect's child. mcp's own stop budget is about 6 s
# (2 s close grace, 2 s SIGTERM before SIGKILL, 2 s for the kill to be observed); 10 s leaves a
# few seconds of margin. Past it the child is abandoned, as mcp itself abandons it.
REAP_TIMEOUT_S = 10.0


class PluginUnavailable(Exception):
    """The plugin's child is down and inside its restart backoff."""

    def __init__(self, plugin: str, retry_after_s: int) -> None:
        super().__init__(f"plugin {plugin!r} is unavailable")
        self.plugin = plugin
        self.retry_after_s = retry_after_s


class ChildSupervisor:
    """Owns one plugin's child process: spawn, detect exit, restart with backoff.

    States: ``starting`` (never run), ``running``, ``exited`` (died, waiting out its backoff),
    ``restarting`` (a spawn after an exit is in progress).
    """

    def __init__(
        self,
        plugin: str,
        command: str,
        args: Sequence[str],
        env: Mapping[str, str],
        *,
        workdir: Path | None = None,
        backoff_initial: float = INITIAL_BACKOFF_S,
        backoff_max: float = MAX_BACKOFF_S,
        stable_after: float = STABLE_AFTER_S,
        poll_interval: float = POLL_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.plugin = plugin
        self._backoff_initial = backoff_initial
        self._backoff_max = backoff_max
        self._stable_after = stable_after
        self._poll_interval = poll_interval
        self._clock = clock
        self._owns_workdir = workdir is None
        self._workdir = workdir or Path(tempfile.mkdtemp(prefix=f"cisternal-gw-{plugin}-"))
        self.transport = _ChildTransport(
            self,
            command,
            list(args),
            env=dict(env) or None,
            cwd=str(self._workdir),
            keep_alive=True,
        )
        self._state = "starting"
        self._has_run = False
        self._backoff = backoff_initial
        self._next_attempt = 0.0
        self._started_at: float | None = None
        # The options the proxy last connected with. A respawn must reuse them: StdioTransport
        # refuses to replace a session built for different options while another client uses it.
        self._last_options: Any = None
        self._lock = asyncio.Lock()

    @property
    def workdir(self) -> Path:
        return self._workdir

    @property
    def state(self) -> str:
        """One of ``starting``, ``running``, ``exited`` (waiting out its backoff), ``restarting``."""
        return self._state

    def is_alive(self) -> bool:
        """True while the child's connection task runs and its session is not dead."""
        task = self.transport._connect_task
        return task is not None and not task.done() and not self.transport._is_session_dead()

    def retry_after_s(self) -> int:
        """Whole seconds until a spawn is allowed, or 0 when one is allowed now."""
        remaining = self._next_attempt - self._clock()
        return math.ceil(remaining) if remaining > 0 else 0

    def gate(self) -> None:
        """Raise ``PluginUnavailable`` if the child is down and still inside its backoff.

        Every spawn goes through here, including the one a tool call triggers, so no route can
        skip the schedule. A live child always passes.
        """
        if self.is_alive():
            return
        if self._state == "running":
            self._record_exit()  # died before the monitor noticed
        if self._state == "exited" and self._clock() < self._next_attempt:
            raise PluginUnavailable(self.plugin, self.retry_after_s())

    def status(self) -> dict[str, Any]:
        """Health view: state and retry time only. No command, path or environment."""
        if self._state == "running" and not self.is_alive():
            self._record_exit()
        state = "running" if self.is_alive() else self._state
        payload: dict[str, Any] = {"state": state, "exit_code": None}
        if self._state == "exited":
            payload["retry_after_s"] = self.retry_after_s()
        return payload

    async def supervise(self) -> None:
        """Monitor loop: notice exits and restart the child once its backoff has elapsed."""
        while True:
            try:
                if self._state == "running" and not self.is_alive():
                    self._record_exit()
                # Restart only with options a proxy has supplied, so the respawned session
                # matches the one clients expect. The first spawn happens on the first call.
                if (
                    self._state == "exited"
                    and self._last_options is not None
                    and not self.is_alive()
                    and self._clock() >= self._next_attempt
                ):
                    await self.transport.connect(transport_options=self._last_options)
            except PluginUnavailable:
                pass
            except Exception:  # a failed spawn is recorded and retried, never fatal
                logger.warning("plugin %s spawn failed", self.plugin, exc_info=True)
            await asyncio.sleep(self._poll_interval)

    async def stop(self) -> None:
        """Stop the child and remove a workdir this supervisor created."""
        await self.transport.disconnect()
        if self._owns_workdir:
            shutil.rmtree(self._workdir, ignore_errors=True)

    async def spawn(self, **kwargs: Any) -> Any:
        """Entry point for ``_ChildTransport.connect``. Gated unless the child is alive."""
        async with self._lock:
            if self.is_alive():
                return await StdioTransport.connect(self.transport, **kwargs)
            self.gate()
            self._state = "restarting" if self._has_run else "starting"
            try:
                session = await StdioTransport.connect(self.transport, **kwargs)
            except BaseException:
                # BaseException, not Exception: a start-up cancelled mid-connect is a failed
                # spawn too. Otherwise the state stays "starting"/"restarting" with no backoff
                # and no scheduled restart. The exception is re-raised, cancellation included.
                self._spawn_failed()
                await self._reap_started_child()
                raise
            self._has_run = True
            self._started_at = self._clock()
            self._state = "running"
            return session

    async def _reap_started_child(self) -> None:
        """Stop the child a cancelled or failed connect already started.

        ``StdioTransport.connect`` publishes ``_connect_task`` (which starts the child) before it
        waits for the handshake. Cancelling the caller does not cancel that task, so without this
        the child keeps running with no session, ``is_alive()`` stays true, and no restart happens.
        Cancelling the task ends its stdio client, which stops the process. ``disconnect()`` then
        forgets the finished task, so a later connect starts fresh. ``disconnect()`` alone is not
        enough: a child stuck in the handshake never reaches the ``stop_event`` wait.

        The caller is already cancelled here, and may be cancelled again (a second
        ``Task.cancel()``, or an anyio scope re-delivering its cancel). The stop therefore runs in
        its own task, which no cancel of the caller reaches. The caller waits for it and absorbs
        any further cancel, so the supervisor lock stays held until the child is gone. Afterwards
        the caller's cancel count is restored, so the original exception still propagates and a
        ``asyncio.timeout`` around the spawn still converts into ``TimeoutError``.
        """
        task = self.transport._connect_task
        if task is None or task.done():
            return
        task.cancel()
        caller = asyncio.current_task()
        base = caller.cancelling() if caller is not None else 0
        reaper = asyncio.ensure_future(self._stop_connect_task(task))
        while not reaper.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({reaper})
        if caller is not None:
            while caller.cancelling() > base:
                caller.uncancel()
        if not reaper.cancelled() and reaper.exception() is not None:
            logger.warning("plugin %s child stop failed", self.plugin, exc_info=reaper.exception())

    async def _stop_connect_task(self, task: asyncio.Task[None]) -> None:
        """Wait for a cancelled connect task to finish, then forget it. Bounded by REAP_TIMEOUT_S."""
        try:
            async with asyncio.timeout(REAP_TIMEOUT_S):
                await asyncio.wait({task})
                await self.transport.disconnect()
        except TimeoutError:
            logger.warning(
                "plugin %s child did not stop within %.0f s; abandoning it",
                self.plugin,
                REAP_TIMEOUT_S,
            )

    def _record_exit(self) -> None:
        now = self._clock()
        if self._started_at is not None and now - self._started_at >= self._stable_after:
            self._backoff = self._backoff_initial
        self._state = "exited"
        self._started_at = None
        self._schedule_retry(now)

    def _spawn_failed(self) -> None:
        self._state = "exited"
        self._schedule_retry(self._clock())

    def _schedule_retry(self, now: float) -> None:
        self._next_attempt = now + self._backoff
        self._backoff = min(self._backoff * 2, self._backoff_max)


class _ChildTransport(StdioTransport):
    """A ``StdioTransport`` whose every (re)spawn goes through the supervisor's gate."""

    def __init__(self, supervisor: ChildSupervisor, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._supervisor = supervisor

    async def connect(self, *, transport_options: Any = None, **session_kwargs: Any) -> Any:
        if transport_options is not None:
            self._supervisor._last_options = transport_options
        return await self._supervisor.spawn(transport_options=transport_options, **session_kwargs)


async def cancel_task(task: asyncio.Task[None] | None) -> None:
    """Cancel a supervise task and wait for it to finish."""
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
