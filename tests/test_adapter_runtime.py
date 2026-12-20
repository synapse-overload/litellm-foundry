"""The generated file, loaded the way the proxy loads it, leaves one retry owner.

The runtime probe starts LiteLLM's real startup, which changes process-wide
hooks, so it runs in its own process. It also raises when a client's retry or
fallback keys, or a 503, reach LiteLLM's router or a second target unadmitted.
"""

import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "OBSERVATIONS "


class ProductionLoadTests(unittest.TestCase):
    def test_effective_settings_and_sends_agree_with_the_controller(self):
        result = subprocess.run(
            [sys.executable, "-m", "tests.adapter_runtime"],
            cwd=ROOT,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        line = next(row for row in result.stdout.splitlines() if row.startswith(PREFIX))
        summary = json.loads(line.removeprefix(PREFIX))

        retries = summary["retries"]
        self.assertEqual(retries["router_budget"], 0)
        self.assertEqual(retries["fallbacks"], [None, None, None])
        self.assertIsNone(retries["group_policy"])
        self.assertEqual(
            retries["route_budgets"], {"runtime-backup": 0, "runtime-test": 0}
        )
        self.assertEqual(retries["policy"]["DefaultRetries"], 0)
        self.assertEqual(retries["policy"]["RateLimitErrorRetries"], 0)
        self.assertEqual(retries["policy"]["ServiceUnavailableErrorRetries"], 0)
        self.assertFalse(summary["router"]["enable_mid_stream_fallback_continuation"])

        # Each of these failed once on the primary and was sent once.
        self.assertEqual(summary["controls_admissions"], 4)
        self.assertFalse(summary["backup_admitted"])
        for label, control in summary["controls"].items():
            with self.subTest(label):
                self.assertEqual(control, {"status": 500, "targets": ["runtime-test"]})
        self.assertEqual(
            summary["unavailable"], {"status": 200, "sends": 2, "retries_503": 1}
        )


if __name__ == "__main__":
    unittest.main()
