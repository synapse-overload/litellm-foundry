"""Local telemetry lifecycle, storage and overload behavior."""

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from threading import Event
import time
from typing import override
import unittest
from unittest.mock import patch
from uuid import uuid4

from foundry_local_proxy import paths
from foundry_local_proxy import telemetry_writer as writer
from foundry_local_proxy.foundry_outcomes import FailureClass, Outcome


class TelemetryTests(unittest.TestCase):
    @override
    def setUp(self):
        self.root = Path.cwd() / f".telemetry-test-{uuid4().hex}"
        self.root.mkdir(mode=0o700)
        self.addCleanup(shutil.rmtree, self.root)
        self.directory = self.root / ".local" / "telemetry"
        self.enterContext(patch.object(paths, "state_root", return_value=self.root))
        self.enterContext(patch.dict(os.environ, FOUNDRY_TELEMETRY="1"))
        self.addCleanup(writer.stop)

    def records(self):
        return [
            json.loads(line)
            for path in sorted(self.directory.rglob("*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines()
        ]

    def test_requires_explicit_opt_in(self):
        os.environ["FOUNDRY_TELEMETRY"] = "true"
        writer.start()
        writer.emit("request")
        writer.stop()
        self.assertFalse(writer.enabled())
        self.assertFalse(self.directory.exists())

    def test_lifecycle_rotation_and_retention(self):
        old = self.directory / f"run-{uuid4().hex}" / "00000001.jsonl"
        old.parent.mkdir(parents=True)
        old.touch()
        unrelated = old.with_name("other.jsonl")
        unrelated.touch()
        expired = time.time() - 15 * 86400
        for path in (old, unrelated):
            os.utime(path, (expired, expired))
        with patch.object(writer, "_MAX_BYTES", 200):
            writer.start()
            writer.start()
            self.assertTrue(writer.enabled())
            writer.emit("request", count=3, run_id="spoof", schema_version=0)
            writer.stop()
            writer.stop()
        self.assertFalse(writer.enabled())
        self.assertFalse(old.exists())
        self.assertTrue(unrelated.exists())
        rows = self.records()
        self.assertEqual(
            [r["event"] for r in rows], ["proxy_started", "request", "proxy_stopped"]
        )
        self.assertEqual(rows[1]["count"], 3)
        for row in rows:
            self.assertEqual(row["schema_version"], 1)
            self.assertEqual(row["run_id"], rows[0]["run_id"])
            self.assertEqual(datetime.fromisoformat(row["timestamp"]).tzinfo, UTC)
        files = list(self.directory.glob("*/0*.jsonl"))
        self.assertEqual(len(files), 3)
        if os.name != "nt":
            for path in files:
                self.assertEqual(path.stat().st_mode & 0o077, 0)
                self.assertEqual(path.parent.stat().st_mode & 0o077, 0)

    def test_result_labels_are_plain_strings_beside_the_old_fields(self):
        writer.start()
        writer.emit(
            "request_completed",
            outcome="missing_usage",
            source="unknown",
            result=Outcome.FAILED,
            failure=FailureClass.SERVER,
            partial_output=True,
        )
        writer.emit("request_completed", outcome="success", source="azure")
        writer.stop()
        _, new, old, _ = self.records()
        self.assertEqual(
            (new["result"], new["failure"], new["partial_output"]),
            ("failed", "server", True),
        )
        # A record that predates results is still a valid record without them.
        self.assertEqual(old["schema_version"], 1)
        self.assertNotIn("result", old)

    def test_full_queue_drops_without_waiting_and_still_drains(self):
        entered = Event()
        release = Event()
        original = writer._Writer.write

        def stall(instance, record):
            entered.set()
            release.wait(5)
            original(instance, record)

        with (
            patch.object(writer, "_QUEUE_SIZE", 1),
            patch.object(writer._Writer, "write", stall),
        ):
            writer.start()
            try:
                self.assertTrue(entered.wait(2))
                writer.emit("first")
                writer.emit("overflow")
                self.assertEqual(writer.dropped(), 1)
            finally:
                release.set()
                writer.stop()
        self.assertEqual(writer.dropped(), 1)
        self.assertEqual(
            [r["event"] for r in self.records()],
            ["proxy_started", "first", "proxy_stopped"],
        )

    def test_sigterm_writes_the_last_records_and_still_ends_the_process(self):
        # A second signal comes at the worst moment: while the writer stops.
        code = """\
import signal
from foundry_local_proxy import foundry_proxy_server, telemetry_writer

stop = telemetry_writer.stop

def interrupted_stop():
    with telemetry_writer._lock:
        signal.raise_signal(signal.SIGTERM)
    stop()

telemetry_writer.start()
telemetry_writer.stop = interrupted_stop
signal.signal(signal.SIGTERM, foundry_proxy_server.flush_telemetry)
telemetry_writer.emit("request")
signal.raise_signal(signal.SIGTERM)
"""
        environment = {**os.environ, paths.STATE_VARIABLE: str(self.root)}

        result = subprocess.run(
            [sys.executable, "-c", code], env=environment, check=False, timeout=60
        )

        self.assertEqual(
            [record["event"] for record in self.records()],
            ["proxy_started", "request", "proxy_stopped"],
        )
        if os.name != "nt":
            self.assertEqual(result.returncode, -signal.SIGTERM)

    def test_storage_failure_does_not_prevent_restart(self):
        self.directory.parent.touch()
        writer.start()
        writer.emit("request")
        writer.stop()
        self.assertGreater(writer.dropped(), 0)
        self.directory.parent.unlink()
        writer.start()
        writer.emit("invalid", duration=float("nan"))
        writer.emit("valid")
        writer.stop()
        self.assertEqual(writer.dropped(), 1)
        self.assertEqual(self.records()[1]["event"], "valid")
