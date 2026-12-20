"""Exercise the offline commands against private, synthetic telemetry."""

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import proxy
from scripts import telemetry_writer as writer
from scripts.telemetry_replay import Request, simulate
from scripts.telemetry_report import Event, _budget, _timeline


class ReportTests(unittest.TestCase):
    def test_rolling_input_expires_before_output_and_estimates_are_not_usage(self):
        def snapshot(at):
            return Event(
                at,
                "run",
                "model",
                "budget_snapshot",
                {
                    "queue_depth": 1,
                    "blocker": "rpm-1s",
                    "local_used": 90,
                    "effective_tpm": 100,
                    "smallest_cost": 5,
                },
            )

        data = {
            "source": "azure",
            "total_ms": 65000,
            "dispatch_ms": 5000,
            "actual_input": 70,
            "actual_output": 10,
        }
        events = [
            Event(65, "run", "model", "request_completed", data),
            Event(
                65, "run", "model", "request_completed", {**data, "source": "litellm"}
            ),
            snapshot(64),
            snapshot(65),
            snapshot(70),
        ]
        samples, peak, missing = _timeline(events, 64)
        self.assertEqual([s.actual for s in samples], [70, 10, 10])
        self.assertEqual((peak, missing), (70, 1))
        text = "\n".join(_budget(samples, peak, missing))
        self.assertIn("Queued utilization 20%", text)
        self.assertIn("rpm-1s=6", text)
        self.assertIn("opportunity: 0s", text)

    def test_commands_read_rotated_writer_output_and_skip_partial_lines(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(writer, "ROOT", root))
        self.enterContext(patch.dict("os.environ", FOUNDRY_TELEMETRY="1"))
        self.enterContext(patch.object(writer, "_MAX_BYTES", 200))
        writer.start()
        try:
            writer.emit(
                "budget_snapshot", deployment="test", local_used=12, queue_depth=1
            )
            writer.emit(
                "request_completed",
                deployment="test",
                source="azure",
                outcome="success",
                attempt=1,
                actual_input=8,
                actual_output=2,
                estimated_input=9,
                cost=12,
                reserved_output=2,
                total_ms=1000,
                dispatch_ms=200,
                configured_tpm=1000,
                configured_rpm=600,
                extra="private-message",
            )
            writer.emit(
                "budget_snapshot", deployment="test", local_used=10, queue_depth=0
            )
        finally:
            writer.stop()
        (root / "partial.jsonl").write_bytes(b"{")
        page = root / "report.html"
        output = StringIO()
        with redirect_stdout(output):
            for cmd in (
                ["stats", "--by-deployment", "--last", "1h"],
                ["report", "--output", str(page), "--compare-runs"],
                ["replay"],
            ):
                self.assertEqual(proxy.main([*cmd, "--directory", str(root)]), 0)
        self.assertIn("Skipped records/files: 1", output.getvalue())
        self.assertIn("alternative:", output.getvalue())
        html = page.read_text(encoding="utf-8")
        self.assertIn("Peak known actual (60s): 10", html)
        self.assertIn("<svg", html)
        self.assertNotIn("private-message", html + output.getvalue())

    def test_replay_rechecks_capacity_when_a_reservation_settles(self):
        trace = [Request(0, 5, 80, 30, 50, 30, 5), Request(1, 1, 40, 20, 20, 20, 2)]
        self.assertEqual(simulate(trace, 100, None), ([0, 4], 6, 0))
        self.assertEqual(simulate(trace, 100, None, 0, 0), ([0, 0], 5, 0))
