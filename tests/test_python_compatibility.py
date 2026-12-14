"""The Azure commands also run on plain Python 3.13, as the README promises."""

import ast
from pathlib import Path
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
OLDEST_SUPPORTED_PYTHON = (3, 13)


class PythonCompatibilityTests(unittest.TestCase):
    def test_scripts_use_no_newer_syntax(self):
        for path in sorted(SCRIPTS.glob("*.py")):
            with self.subTest(module=path.name):
                ast.parse(
                    path.read_text(encoding="utf-8"),
                    path.name,
                    feature_version=OLDEST_SUPPORTED_PYTHON,
                )
