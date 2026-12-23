from typing import override
import unittest
from unittest import mock

from foundry_dev_tools import dev_tools


class DevToolsTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.subprocess_run = self.enterContext(
            mock.patch.object(dev_tools.subprocess, "run")
        )
        self.subprocess_run.return_value.returncode = 0

    def commands(self) -> list[list[str]]:
        # Drop the leading "<python> -m" that every tool invocation shares.
        return [call.args[0][2:] for call in self.subprocess_run.call_args_list]

    def test_lint_verifies_without_rewriting_files(self) -> None:
        self.assertEqual(dev_tools.lint([]), 0)

        self.assertEqual(
            self.commands(),
            [["ruff", "check"], ["ruff", "format", "--diff"]],
        )

    def test_lint_fix_applies_fixes_formats_then_reports_what_is_left(self) -> None:
        self.assertEqual(dev_tools.lint(["--fix"]), 0)

        self.assertEqual(
            self.commands(),
            [
                ["ruff", "check", "--fix", "--exit-zero"],
                ["ruff", "format"],
                ["ruff", "check"],
            ],
        )

    def test_lint_fails_when_any_step_fails(self) -> None:
        self.subprocess_run.side_effect = [
            mock.Mock(returncode=0),
            mock.Mock(returncode=1),
        ]

        self.assertEqual(dev_tools.lint([]), 1)
        self.assertEqual(self.subprocess_run.call_count, 2)

    def test_typecheck_covers_windows_and_linux(self) -> None:
        self.subprocess_run.side_effect = [
            mock.Mock(returncode=1),
            mock.Mock(returncode=0),
        ]

        self.assertEqual(dev_tools.typecheck([]), 1)
        self.assertEqual(
            self.commands(),
            [
                ["mypy", "--platform", "win32", "--cache-dir", ".mypy_cache/win32"],
                ["mypy", "--platform", "linux", "--cache-dir", ".mypy_cache/linux"],
            ],
        )
