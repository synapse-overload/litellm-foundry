"""Run the checkout's unittest suite or individual unittest selectors."""

from pathlib import Path
import sys
import unittest


def main() -> None:
    tests = Path(__file__).resolve().parents[1] / "tests"
    args = sys.argv[1:] or ["discover", "-s", str(tests)]
    unittest.main(module=None, argv=["test", *args])
