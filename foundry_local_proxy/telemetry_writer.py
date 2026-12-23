"""Opt-in, best-effort local telemetry. Callers supply only safe primitive fields."""

import atexit
from contextlib import suppress
from datetime import UTC, datetime
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue, ShutDown
from threading import Lock, Thread
import time
from typing import TYPE_CHECKING, BinaryIO
from uuid import uuid4

if TYPE_CHECKING or __package__:
    from . import paths
    from .private_files import _reject_links
else:
    import paths
    from private_files import _reject_links

_QUEUE_SIZE = 1024
_MAX_BYTES = 8 * 1024 * 1024
_RETENTION_DAYS = 14
_STOP_TIMEOUT = 1.0


def _prune(directory: Path) -> None:
    """Only remove expired segments in directories named by this writer."""
    try:
        days = int(os.environ.get("FOUNDRY_TELEMETRY_DAYS", str(_RETENTION_DAYS)))
    except ValueError:
        days = _RETENTION_DAYS
    cutoff = time.time() - (days if 1 <= days <= 365 else _RETENTION_DAYS) * 86400
    with suppress(OSError):
        for run in directory.glob("run-" + "[0-9a-f]" * 32):
            with suppress(OSError):
                _reject_links(run)
                for path in run.glob("[0-9]" * 8 + ".jsonl"):
                    with suppress(OSError):
                        if path.lstat().st_mtime < cutoff:
                            path.unlink()
                if not any(run.iterdir()) and run.stat().st_mtime < cutoff:
                    run.rmdir()


class _Writer:
    def __init__(self) -> None:
        self.run_id = uuid4().hex
        self.directory = (
            paths.STATE_ROOT / ".local" / "telemetry" / f"run-{self.run_id}"
        )
        self.queue: Queue[dict[str, object]] = Queue(_QUEUE_SIZE)
        self.thread = Thread(target=self.run, name="telemetry", daemon=True)
        self.drops = 0
        self.stream: BinaryIO | None = None
        self.segment = 0
        self.size = 0

    def record(self, event: str, fields: dict[str, object]) -> dict[str, object]:
        fields.update(
            schema_version=1,
            timestamp=datetime.now(UTC).isoformat(),
            run_id=self.run_id,
            event=event,
        )
        return fields

    def close(self) -> None:
        if self.stream is not None:
            with suppress(OSError):
                self.stream.close()
            self.stream = None

    def write(self, record: dict[str, object]) -> None:
        try:
            line = (json.dumps(record, allow_nan=False) + "\n").encode()
            if self.stream is None or self.size + len(line) > _MAX_BYTES:
                self.close()
                _reject_links(self.directory)
                if not self.segment:
                    # A private directory protects inherited Windows permissions.
                    self.directory.mkdir(mode=0o700, parents=True)
                    _reject_links(self.directory)
                self.segment += 1
                path = self.directory / f"{self.segment:08d}.jsonl"
                self.stream = open(  # noqa: SIM115 - closed on rotation and shutdown
                    path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)
                )
                self.size = 0
            self.stream.write(line)
            self.stream.flush()
            self.size += len(line)
        except Exception:
            self.close()
            with _lock:
                self.drops += 1

    def run(self) -> None:
        try:
            deadline = time.monotonic()
            while True:
                if time.monotonic() >= deadline:
                    with suppress(OSError):
                        _reject_links(self.directory.parent)
                        _prune(self.directory.parent)
                    deadline = time.monotonic() + 86400
                try:
                    record = self.queue.get(timeout=max(0, deadline - time.monotonic()))
                except Empty:
                    continue
                except ShutDown:
                    break
                self.write(record)
            self.write(self.record("proxy_stopped", {"dropped": self.drops}))
        finally:
            self.close()


_lock = Lock()
_writer: _Writer | None = None
_last_drops = 0


def start() -> None:
    """Start once per run, without touching the filesystem on the caller's thread."""
    global _writer
    with _lock:
        if os.getenv("FOUNDRY_TELEMETRY") != "1" or _writer is not None:
            return
        try:
            writer = _Writer()
            writer.queue.put_nowait(writer.record("proxy_started", {}))
            writer.thread.start()
        except Exception:
            return
        _writer = writer


def enabled() -> bool:
    return _writer is not None


def emit(event: str, **fields: object) -> None:
    """Never wait for queue space or disk access."""
    with _lock:
        writer = _writer
        if writer is None:
            return
        try:
            writer.queue.put_nowait(writer.record(event, fields))
        except Full:
            writer.drops += 1
        except ShutDown:
            pass


def dropped() -> int:
    """Return rejected and failed writes for the current or most recent run."""
    with _lock:
        return _writer.drops if _writer else _last_drops


def stop() -> None:
    """Drain even a full queue, but bound the wait for a stalled filesystem."""
    global _writer, _last_drops
    with _lock:
        writer = _writer
        if writer is None:
            return
        writer.queue.shutdown()
    with suppress(RuntimeError):
        writer.thread.join(timeout=_STOP_TIMEOUT)
    with _lock:
        if _writer is writer:
            _last_drops = writer.drops
            _writer = None


atexit.register(stop)
