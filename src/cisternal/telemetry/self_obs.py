"""Self-observability: StatusReport and liveness probe (CH-12, CH-11).

Provides consumer-side evidence of pipeline health via heartbeat/write-probe.
CH-12: heartbeat_alive/write_probe_ok determined by consumer-side evidence:
  - Record JsonlExporter output file mtime+size at each heartbeat enqueue.
  - On next heartbeat, re-stat. If both advanced, both flags True.
  - If neither advances within 2x interval, dead QueueListener detected (EC-3).
"""

import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .pipeline import get_pipeline

_log = logging.getLogger(__name__)

# Global state for heartbeat thread and liveness tracking
_heartbeat_thread = None
_heartbeat_owner = None  # the EventPipeline the live heartbeat thread serves
_heartbeat_lock = threading.Lock()
_heartbeat_interval = 0.05  # 50ms default, same as tests
_last_stat = {"mtime": None, "size": None, "ts": None, "last_growth_ts": None}
_jsonl_path = None
_last_ec3_warn: float = 0.0


@dataclass
class StatusReport:
    """Health status of the telemetry pipeline.

    Fields document both producer-side (events_emitted) and consumer-side
    (pipeline_alive, heartbeat_alive via write-probe) evidence.
    """

    pipeline_alive: bool
    """QueueListener thread is_alive()."""

    queue_depth: int
    """Current number of records waiting in the queue."""

    events_emitted: int
    """Total records put_nowait (producer counter)."""

    events_exported: int
    """Total records exported by exporters (consumer counter)."""

    drop_count: int
    """Records dropped due to queue full (put_nowait exceeded capacity)."""

    heartbeat_alive: bool
    """(CH-12) Consumer-side liveness: last heartbeat caused output file to grow."""

    write_probe_ok: bool
    """(CH-12) Last heartbeat write probe succeeded (file mtime/size advanced)."""


def _heartbeat_daemon(interval: float, owner: object | None = None) -> None:
    """Emit periodic heartbeat events and track file liveness (CH-12).

    Runs as a daemon thread started by init_pipeline().
    Every interval, emits a "heartbeat" event and probes the JSONL output file.

    Args:
        interval: Seconds between heartbeats.
        owner: The EventPipeline this thread was started for. Once the global
            pipeline is no longer ``owner`` (shut down, or replaced by a later
            init()), the thread exits instead of emitting into a pipeline it
            doesn't belong to -- otherwise a stale thread keeps its old
            interval forever and leaks heartbeats into every later pipeline.
            None keeps the legacy "serve whatever pipeline is current" loop.
    """
    from .context import _build_record

    while True:
        try:
            time.sleep(interval)
            pipeline = get_pipeline()
            if owner is not None and pipeline is not owner:
                return
            if pipeline is None:
                continue

            # Emit heartbeat event
            record = _build_record("heartbeat")
            if record is not None:
                pipeline.emit(record)

            # Probe the JSONL file for growth (consumer-side evidence)
            _probe_jsonl_file()

        except Exception as exc:
            # Never crash the heartbeat thread
            _log.debug("heartbeat iteration failed: %s", exc)


def _check_ec3_warn() -> None:
    """Check if pipeline is dead and emit a warn-and-continue message.

    EC-3 mitigation: if the pipeline is not alive and we have staleness
    data showing file hasn't grown within 2x the heartbeat interval,
    warn to stderr but don't restart.
    """
    import sys

    from .pipeline import get_pipeline as _get_pipeline

    p = _get_pipeline()
    if p is None or p.is_alive():
        return

    with _heartbeat_lock:
        last_growth = _last_stat.get("last_growth_ts")
        interval = _heartbeat_interval

    if last_growth is None:
        return

    staleness = time.time() - last_growth
    if staleness > 2 * interval:
        print(
            f"[cisternal] WARNING: pipeline consumer dead "
            f"(staleness={staleness:.1f}s); "
            "EC-3: warn-and-continue policy active",
            file=sys.stderr,
        )


def _maybe_warn_ec3() -> None:
    """Rate-limited EC-3 warn check (once per 60 seconds)."""
    global _last_ec3_warn

    now = time.time()
    if now - _last_ec3_warn < 60.0:
        return
    _last_ec3_warn = now
    _check_ec3_warn()


def _probe_jsonl_file() -> None:
    """Probe the JSONL output file mtime+size to detect consumer-side liveness.

    CH-12: On each heartbeat, stat the file. If both mtime and size advanced
    since last probe, set heartbeat_alive=True and write_probe_ok=True.
    If neither advances for 2x interval, consumer (QueueListener) is dead.
    """
    global _last_stat, _jsonl_path

    if _jsonl_path is None or not _jsonl_path.exists():
        return

    try:
        stat = os.stat(_jsonl_path)
        mtime = stat.st_mtime
        size = stat.st_size
        now = time.time()

        with _heartbeat_lock:
            # First stat case: initialize baseline (do not set last_growth_ts yet)
            if _last_stat["mtime"] is None:
                _last_stat["mtime"] = mtime
                _last_stat["size"] = size
                _last_stat["ts"] = now
                # last_growth_ts remains None until second probe confirms growth
                return

            # Size growth alone is sufficient (coarse-mtime filesystems may not update mtime)
            # Both are set together with "mtime" at line ~152-153 above (the
            # first-stat baseline case, which returns early), so by this point
            # neither is None.
            last_size = _last_stat["size"]
            last_mtime = _last_stat["mtime"]
            assert last_size is not None
            assert last_mtime is not None
            if size > last_size or mtime > last_mtime:
                # File has grown; consumer is alive
                _last_stat["mtime"] = mtime
                _last_stat["size"] = size
                _last_stat["ts"] = now
                # Only set last_growth_ts after confirming growth in second probe
                _last_stat["last_growth_ts"] = now
            else:
                # No growth in this probe; just update the probe timestamp
                _last_stat["ts"] = now

    except Exception as exc:
        _log.debug("jsonl probe failed: %s", exc)

    # Check and emit EC-3 warn if pipeline is dead (at end of probe)
    _maybe_warn_ec3()


def _start_heartbeat(
    interval: float, jsonl_path: Path | None, owner: object | None = None
) -> None:
    """Start the heartbeat daemon thread (called by init_pipeline).

    Args:
        interval: Seconds between heartbeats.
        jsonl_path: Path to the JSONL output file for liveness probing.
        owner: The EventPipeline the thread serves. A new owner (re-init after
            shutdown_pipeline()) gets a fresh thread at its own interval; the
            previous thread notices it lost ownership and exits on its own.
    """
    global _heartbeat_thread, _heartbeat_owner, _jsonl_path, _heartbeat_interval, _last_stat

    with _heartbeat_lock:
        if _heartbeat_thread is None or (
            owner is not None and owner is not _heartbeat_owner
        ):
            _jsonl_path = jsonl_path
            _heartbeat_interval = interval
            _heartbeat_owner = owner
            # Liveness evidence belongs to the previous pipeline's file; a new
            # owner starts from no evidence rather than inheriting "alive".
            _last_stat = {"mtime": None, "size": None, "ts": None, "last_growth_ts": None}
            _heartbeat_thread = threading.Thread(
                target=_heartbeat_daemon, args=(interval, owner), daemon=True
            )
            _heartbeat_thread.start()


def status() -> StatusReport:
    """Return current pipeline status with consumer-side liveness evidence.

    CH-12: heartbeat_alive and write_probe_ok are set based on whether the
    JSONL output file has grown since the last heartbeat. This provides
    consumer-side evidence of a live QueueListener.

    The flags are True if file growth occurred within 2x the heartbeat interval.
    If no growth occurs within that window, the QueueListener is presumed dead (EC-3).

    Returns:
        StatusReport with current pipeline health.
    """
    pipeline = get_pipeline()

    if pipeline is None:
        return StatusReport(
            pipeline_alive=False,
            queue_depth=0,
            events_emitted=0,
            events_exported=0,
            drop_count=0,
            heartbeat_alive=False,
            write_probe_ok=False,
        )

    # Check consumer-side liveness: has the file grown recently?
    heartbeat_alive = False
    write_probe_ok = False

    with _heartbeat_lock:
        if _last_stat["last_growth_ts"] is not None:
            # File has grown at least once
            now = time.time()
            time_since_last_growth = now - _last_stat["last_growth_ts"]

            # If file has grown recently (within 2x interval), it's alive
            if time_since_last_growth < (2 * _heartbeat_interval):
                heartbeat_alive = True
                write_probe_ok = True

    return StatusReport(
        pipeline_alive=pipeline.is_alive(),
        queue_depth=pipeline.queue_depth,
        events_emitted=pipeline.events_emitted,
        events_exported=pipeline.events_exported,
        drop_count=pipeline.drop_count,
        heartbeat_alive=heartbeat_alive,
        write_probe_ok=write_probe_ok,
    )
