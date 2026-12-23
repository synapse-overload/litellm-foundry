"""Exercise the offline commands against private, synthetic telemetry."""

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from foundry_local_proxy import paths, proxy
from foundry_local_proxy import telemetry_writer as writer
from foundry_local_proxy.telemetry_replay import Request, simulate
from foundry_local_proxy.telemetry_report import Event, _budget, _summary, _timeline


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
        self.enterContext(patch.object(paths, "state_root", return_value=root))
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

    def completed(self, **fields):
        data = {
            "source": "azure",
            "outcome": "success",
            "attempt": 1,
            "total_ms": 1000,
            "dispatch_ms": 100,
            "actual_input": 8,
            "actual_output": 2,
            "estimated_input": 9,
            "cost": 12,
            "reserved_output": 2,
            "configured_tpm": 1000,
            "configured_rpm": 600,
            **fields,
        }
        return Event(10, "run", "model", "request_completed", data)

    def test_results_summarize_new_records_and_leave_old_ones_alone(self):
        old = self.completed()
        # A record from before results were observed has neither new key.
        self.assertNotIn("result", old.data)
        text = "\n".join(_summary([old, old]))
        self.assertNotIn("Results", text)
        self.assertIn("Completed 2: success=2", text)

        events = [
            old,
            self.completed(result="completed"),
            self.completed(result="truncated"),
            self.completed(
                outcome="missing_usage",
                result="failed",
                failure="server",
                partial_output=True,
            ),
        ]
        text = "\n".join(_summary(events))
        self.assertIn("Results 3/4: completed=1, truncated=1, failed=1", text)
        self.assertIn("failure classes: server=1", text)
        self.assertIn("failed after output 1", text)
        # Settlement and usage source are separate facts and still reported.
        self.assertIn("Completed 4: success=3, missing_usage=1", text)
        self.assertIn("Usage sources: azure=4", text)

    def test_labels_outside_the_fixed_sets_never_reach_a_report(self):
        hostile = "SECRET prompt text <script>"
        events = [
            self.completed(result=hostile, failure="req-SECRET-1"),
            self.completed(result={"nested": hostile}, failure=hostile),
            self.completed(result="failed", failure=hostile, partial_output="yes"),
        ]
        text = "\n".join(_summary(events))
        self.assertIn("Results 3/3: unknown=2, failed=1", text)
        self.assertIn("failure classes: unknown=3", text)
        self.assertNotIn("failed after output", text)
        self.assertNotIn("SECRET", text)

    def test_old_and_new_records_share_a_file_and_commands_read_both(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(paths, "state_root", return_value=root))
        self.enterContext(patch.dict("os.environ", FOUNDRY_TELEMETRY="1"))
        writer.start()
        try:
            base = self.completed().data
            writer.emit("request_completed", deployment="test", **base)
            writer.emit(
                "request_completed",
                deployment="test",
                **base,
                result="refused",
                message="SECRET message text",
                request_id_from_provider="apim-SECRET-2",
            )
        finally:
            writer.stop()
        page = root / "report.html"
        output = StringIO()
        with redirect_stdout(output):
            for cmd in (
                ["stats", "--by-deployment"],
                ["report", "--output", str(page)],
                ["replay"],
            ):
                self.assertEqual(proxy.main([*cmd, "--directory", str(root)]), 0)
        shown = output.getvalue() + page.read_text(encoding="utf-8")
        self.assertIn("Results 1/2: refused=1", shown)
        self.assertNotIn("SECRET", shown)
