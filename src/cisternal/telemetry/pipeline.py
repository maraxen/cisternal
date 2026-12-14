"""EventPipeline: Fan-out core with bounded queue and per-exporter isolation.

The dual-emit fan-out design (G from the decision record):
1. Build ONE normalized Record once (via _build_record on producer thread).
2. Fan out to N exporters, each isolated by try/except.
3. One exporter raising never crashes the caller or starves others.

Fork prohibition (C9):
    Consumer threads do not survive os.fork().
    Use spawn or forkserver; fork is unsupported.
    Per-pid JSONL naming (events.<host>.<pid>.jsonl) requires spawn.
"""

import logging
import queue
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path

from .context import _set_git_state
from .exporter import ExporterBase, JsonlExporter
from .git_state import capture_git_state
from .otlp_exporter import maybe_create_otlp_exporter
from .record import Record

# Global pipeline instance for init()/emit_event()
_global_pipeline = None
_pipeline_lock = threading.Lock()


def _capture_git_state_in_background() -> None:
    """Run capture_git_state() off the init() critical path (spec 260827).

    capture_git_state() itself never raises, but this still wraps it --
    an uncaught exception in a background thread's target just prints a
    traceback to stderr and dies silently rather than affecting anything
    else, but there's no reason to rely on that instead of being explicit.
    """
    try:
        _set_git_state(capture_git_state())
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "background git-state capture failed: %s", exc
        )


class _QueueListenerThread(threading.Thread):
    """Custom consumer thread for the bounded queue.

    Dequeues Records and fan-outs to each exporter in isolation.
    One exporter raising never affects the caller or other exporters.
    """

    def __init__(self, q: queue.Queue, exporters: list[ExporterBase]) -> None:
        """Initialize the consumer thread.

        Args:
            q: The bounded queue.
            exporters: List of exporters to fan-out to.
        """
        super().__init__(daemon=True)
        self._queue = q
        self._exporters = exporters
        self._stop_event = threading.Event()
        self._export_count = 0

    def run(self) -> None:
        """Main loop: dequeue Records and fan-out to exporters."""
        while not self._stop_event.is_set():
            try:
                # Wait for a record with timeout
                record = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue

            if record is None:
                # Sentinel for shutdown
                break

            # Fan-out to each exporter in isolation
            for exporter in self._exporters:
                try:
                    exporter.export(record)
                except Exception as e:
                    # Never raise; log and continue to next exporter
                    print(
                        f"[cisternal] Exporter {type(exporter).__name__} raised: {e}",
                        file=sys.stderr,
                    )
            self._export_count += 1

    def stop(self) -> None:
        """Signal the thread to stop."""
        self._stop_event.set()


class EventPipeline:
    """Non-blocking event pipeline with bounded queue and per-exporter isolation.

    Fan-out core (design G):
    - Enqueue a Record (put_nowait; drop if full).
    - Consumer thread dequeues and calls each exporter in isolation.
    - One exporter raising is caught; others still run.
    """

    def __init__(
        self,
        queue_size: int = 10000,
        exporters: list[ExporterBase] | None = None,
        min_level: int | None = None,
    ) -> None:
        """Initialize the event pipeline.

        Args:
            queue_size: Size of the bounded queue. Exceeded → drop.
            exporters: List of ExporterBase instances. If None, uses JsonlExporter
                       with default args (should be overridden; included for tests).
            min_level: Minimum severity level for emission filtering (optional).
        """
        self._queue: queue.Queue[Record | None] = queue.Queue(maxsize=queue_size)
        self._queue_size = queue_size
        self._exporters = exporters or []
        self._drop_count = 0
        self._events_emitted = 0
        self.min_level = min_level

        # Start custom consumer thread
        self._listener = _QueueListenerThread(self._queue, self._exporters)
        self._listener.start()

        self._shutdown = False

    def emit(self, record: Record) -> None:
        """Enqueue a Record for export (non-blocking, put_nowait).

        If queue is full, drop silently and increment drop counter.
        Never blocks the caller (off hot path).

        Args:
            record: Record to emit.
        """
        if self._shutdown:
            return

        try:
            self._queue.put_nowait(record)
            self._events_emitted += 1
        except queue.Full:
            # Queue full → drop on full (never block caller)
            self._drop_count += 1

    def shutdown(self, timeout: float = 2.0) -> None:
        """Drain queued records, then flush and close exporters.

        A True return from an emit helper means the record was enqueued, not
        written. This method writes that queue out: it puts a sentinel on the
        queue and joins the listener so every record ahead of the sentinel is
        exported. Exporters are flushed and then closed, and flush runs only
        after the drain. ``timeout`` (default 2.0 seconds) bounds the call.
        If the listener is still alive when that budget is spent, ``stop()``
        is the fallback and records still queued can be lost.

        Args:
            timeout: Maximum seconds to wait. Shutdown does not exceed this.
        """
        if self._shutdown:
            return

        self._shutdown = True
        deadline = time.monotonic() + timeout

        def _remaining() -> float:
            return max(0.0, deadline - time.monotonic())

        # Sentinel ends the listener loop after earlier records are exported.
        # stop() sets _stop_event, which the loop checks before the next get,
        # so it must not run until the join has timed out.
        try:
            self._queue.put(None, timeout=_remaining())
        except queue.Full:
            pass

        try:
            self._listener.join(timeout=_remaining())
            if self._listener.is_alive():
                self._listener.stop()
                self._listener.join(timeout=_remaining())
        except Exception as e:
            print(
                f"[cisternal] Listener thread shutdown failed: {e}",
                file=sys.stderr,
            )

        for exporter in self._exporters:
            try:
                exporter.flush()
            except Exception as e:
                print(
                    f"[cisternal] Exporter.flush() failed: {e}",
                    file=sys.stderr,
                )

        for exporter in self._exporters:
            try:
                exporter.close()
            except Exception as e:
                print(
                    f"[cisternal] Exporter.close() failed: {e}",
                    file=sys.stderr,
                )

    def is_alive(self) -> bool:
        """Check if consumer thread is alive."""
        return self._listener.is_alive() if self._listener else False

    @property
    def drop_count(self) -> int:
        """Number of events dropped due to queue full."""
        return self._drop_count

    @property
    def queue_depth(self) -> int:
        """Current depth of the queue."""
        return self._queue.qsize()

    @property
    def events_emitted(self) -> int:
        """Total events emitted (enqueued)."""
        return self._events_emitted

    @property
    def events_exported(self) -> int:
        """Total events exported by exporters."""
        return self._listener._export_count


_LEGACY_LOG_DIR_NAME = Path(".cisternal") / "logs"


def _legacy_log_dir() -> Path:
    """Legacy writer default, used when log_dir is unconfigured or env-disabled."""
    return Path.home() / _LEGACY_LOG_DIR_NAME


def resolve_log_dir_from_env(
    *,
    consumer: str | None = None,
    extra_env_vars: Sequence[str] = (),
) -> Path:
    """Resolve JSONL log directory from environment variables only.

    Uses :func:`cisternal.shadow.resolution.resolve_log_dir_env_vars`.
    The first variable that is set decides; an empty or "none" value disables the
    env layer and yields the legacy ``~/.cisternal/logs``. Config files are not
    consulted; use ``resolve_writer_log_dir`` for the full writer resolution.
    """
    # Local import: cisternal.shadow imports this module (via shadow.events).
    from cisternal.shadow.resolution import (
        env_setting,
        is_disabled_value,
        resolve_log_dir_env_vars,
    )

    hit = env_setting(
        resolve_log_dir_env_vars(consumer=consumer, extra_env_vars=extra_env_vars)
    )
    if hit is None or is_disabled_value(hit[1]):
        return _legacy_log_dir()
    return Path(hit[1].strip())


def resolve_writer_log_dir(
    *,
    repo_root: Path | None = None,
    user_config_file: Path | None = None,
    consumer: str | None = None,
    extra_env_vars: Sequence[str] = (),
) -> Path:
    """Resolve the writer's log dir through the shared reader resolver (layers 2-4).

    Falls back to the legacy ``~/.cisternal/logs`` when log_dir is off (nothing
    is configured, or an env var explicitly disabled it). A malformed
    pyproject.toml or user config also falls back, with a stderr warning: the
    writer runs inside the host process and telemetry must never break startup
    (C4/C5). The reader (``cisternal shadow score/check``) still fails loudly
    with exit 3 on the same malformed file.
    """
    import sys

    try:
        # Local import: cisternal.shadow imports this module (via shadow.events).
        from cisternal.shadow.resolution import LogDirOffError, resolve_log_dir

        try:
            return resolve_log_dir(
                cli_arg=None,
                repo_root=repo_root,
                user_config_file=user_config_file,
                consumer=consumer,
                extra_env_vars=extra_env_vars,
            ).path
        except LogDirOffError:
            return _legacy_log_dir()
    except Exception as exc:  # never raise in the host process (C4/C5)
        legacy = _legacy_log_dir()
        print(
            f"[cisternal] Warning: could not resolve log_dir ({exc}); "
            f"writing telemetry to {legacy}",
            file=sys.stderr,
        )
        return legacy


def _normalize_level(level: int | str | None) -> int | None:
    """Normalize a log level (int or string name) to an int, or None if invalid.

    Args:
        level: int (e.g. logging.INFO=20) or string name (e.g. 'WARNING').

    Returns:
        Normalized int level, or None if input is invalid.
        Never raises; invalid inputs return None.
    """
    if level is None or isinstance(level, bool):
        # bool is an int subclass; True/False are never meant as levels.
        return None
    if isinstance(level, int):
        return level
    if isinstance(level, str):
        text = level.strip()
        if text.isdigit():
            return int(text)
        val = logging.getLevelNamesMapping().get(text.upper())
        if isinstance(val, int):
            return val
    return None


def _resolve_min_level(level: int | str | None) -> int | None:
    """Explicit arg > CISTERNAL_LOG_LEVEL > None (no filtering).

    An explicit or env level that doesn't parse disables filtering, and says so
    on stderr instead of silently exporting everything.
    """
    import os

    source, raw = ("level", level) if level is not None else (
        "CISTERNAL_LOG_LEVEL",
        os.getenv("CISTERNAL_LOG_LEVEL"),
    )
    if raw is None:
        return None
    resolved = _normalize_level(raw)
    if resolved is None:
        print(
            f"[cisternal] Warning: unrecognized log level {source}={raw!r}; "
            "level filtering is disabled",
            file=sys.stderr,
        )
    return resolved


def init_pipeline(
    log_dir: Path | None = None,
    max_bytes: int = 10_485_760,
    backup_count: int = 5,
    exporters: list[ExporterBase] | None = None,
    heartbeat_interval: float = 30.0,
    level: int | str | None = None,
) -> EventPipeline:
    """Initialize or return the global EventPipeline (idempotent init, AC-CORE-5).

    If the pipeline is already initialized, return the existing instance.
    Otherwise, create a new one with the given parameters.

    Spec §3.2 (unified with the reader, see ``cisternal.shadow.resolution``):
    log_dir env precedence is CISTERNAL_TELEMETRY_LOG_DIR > CISTERNAL_LOG_DIR >
    BTH_LOG_DIR > CTXP_LOG_DIR, then pyproject ``[tool.cisternal.telemetry]``,
    then the user config ``[telemetry]``. If nothing is configured, or an env
    var explicitly disables log_dir (empty or "none"), the legacy default
    ~/.cisternal/logs is used. A malformed config file, or any other error while
    resolving (deleted cwd, unresolvable home, symlink loop), is reported on
    stderr and also falls back to ~/.cisternal/logs; init never raises here.

    Args:
        log_dir: Directory for JSONL logs. If None, resolves via ``resolve_writer_log_dir``.
        max_bytes: Max file size before rotation.
        backup_count: Backup files to keep.
        exporters: Custom exporters. If None, uses JsonlExporter with log_dir.
        heartbeat_interval: Seconds between liveness heartbeat probes (default 30s).
        level: Minimum severity for ``emit_event`` (see ``cisternal.init``).
            Applied even when the pipeline already exists, if given.

    Returns:
        The global EventPipeline instance.
    """
    global _global_pipeline

    with _pipeline_lock:
        if _global_pipeline is not None:
            # Already initialized; return existing (AC-CORE-5: idempotent).
            # The one exception: an explicit level applies, so a consumer that
            # calls init(level=...) after something else initialized telemetry
            # gets its threshold rather than a silent no-op. init() without a
            # level never changes an existing threshold.
            if level is not None:
                _global_pipeline.min_level = _resolve_min_level(level)
            return _global_pipeline

        # Initialize exporter list (copy to avoid mutating caller's list)
        exporters = list(exporters) if exporters is not None else []

        # Resolve log_dir: explicit > shared reader resolution (env, pyproject, user config) > legacy default
        if log_dir is None:
            log_dir = resolve_writer_log_dir()
        else:
            log_dir = Path(log_dir)

        # Resolve min_level: explicit arg > env var > None (no filtering)
        min_level = _resolve_min_level(level)

        # Write-probe (fall back to tempdir on failure) — spec §3.2
        import os
        import socket
        import tempfile

        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            # Attempt to write a probe file to verify directory is writable
            probe_file = log_dir / ".write_probe"
            probe_file.touch()
            probe_file.unlink()
        except OSError:
            # Directory unwritable; fall back to tempfile
            import sys

            print(
                f"[cisternal] Warning: cannot write to {log_dir}; falling back to tempdir",
                file=sys.stderr,
            )
            log_dir = Path(tempfile.mkdtemp())

        # Always add JSONL exporter with per-pid naming (requires spawn, per C9)
        hostname = socket.gethostname()
        pid = os.getpid()
        jsonl_path = log_dir / f"events.{hostname}.{pid}.jsonl"
        exporters.append(
            JsonlExporter(jsonl_path, max_bytes=max_bytes, backup_count=backup_count)
        )

        otlp_exporter = maybe_create_otlp_exporter()
        if otlp_exporter is not None:
            exporters.append(otlp_exporter)

        _global_pipeline = EventPipeline(exporters=exporters, min_level=min_level)

        # Capture git provenance once per process (spec 260827), in a
        # background thread. Measured at ~70ms in a dirty repo (several git
        # subprocess spawns) -- doing this synchronously here delayed
        # heartbeat startup enough to break heartbeat-timing tests (which
        # assume init() returns near-instantly). Any Record built before this
        # completes just gets None git fields (see git_state.py / Record's
        # docstrings) -- a valid, already-designed degraded state, not a bug.
        threading.Thread(
            target=_capture_git_state_in_background,
            daemon=True,
            name="cisternal-git-state-capture",
        ).start()

        # Start heartbeat daemon thread (CH-12) for liveness detection
        from .self_obs import _start_heartbeat

        _start_heartbeat(
            interval=heartbeat_interval, jsonl_path=jsonl_path, owner=_global_pipeline
        )

        return _global_pipeline


def get_pipeline() -> EventPipeline | None:
    """Get the global pipeline (may be None if not initialized)."""
    global _global_pipeline
    return _global_pipeline


def shutdown_pipeline() -> None:
    """Shutdown the global pipeline."""
    global _global_pipeline
    with _pipeline_lock:
        if _global_pipeline is not None:
            _global_pipeline.shutdown()
            _global_pipeline = None
