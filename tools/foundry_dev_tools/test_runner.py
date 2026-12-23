"""Run the checkout's unittest suite or individual unittest selectors.

The whole suite runs under branch coverage and fails below the floor set in
``pyproject.toml``. Python finds a broken call only when it runs it, so a code
path that no test reaches is one that a dependency upgrade can break unnoticed.
Selectors run without coverage, for a quick edit-and-check loop.
"""

from pathlib import Path
import subprocess
import sys
import unittest

# tools/foundry_dev_tools/<module>.py: the checkout is two directories up.
ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"


def main() -> None:
    selectors = sys.argv[1:]
    if selectors:
        unittest.main(module=None, argv=["test", *selectors])
        return

    sys.exit(run_suite_with_coverage())


def run_suite_with_coverage() -> int:
    """Run every test, child processes included, then enforce the coverage floor."""
    coverage = [sys.executable, "-m", "coverage"]

    # Data left by an earlier run would otherwise be combined into this one.
    run(*coverage, "erase")
    tests = run(*coverage, "run", "-m", "unittest", "discover", "-s", str(TESTS))
    run(*coverage, "combine", "--quiet")
    report = run(*coverage, "report")

    return tests or report


def run(*command: str) -> int:
    """Run a command from the checkout root and return its exit status."""
    return subprocess.run(command, cwd=ROOT, check=False).returncode
