"""Run ruff and mypy on this checkout: ``uv run lint`` and ``uv run typecheck``."""

import argparse
from pathlib import Path
import subprocess
import sys

# tools/foundry_dev_tools/<module>.py: the checkout is two directories up.
ROOT = Path(__file__).resolve().parents[2]

# The checkout is used on both Windows and Linux, and each has its own stubs.
PLATFORMS = ("win32", "linux")


def run_tool(*arguments: str) -> int:
    """Run a development tool from this environment and return its exit status."""
    command = [sys.executable, "-m", *arguments]
    return subprocess.run(command, cwd=ROOT, check=False).returncode


def lint(argv: list[str] | None = None) -> int:
    """Verify lint rules and formatting, or repair them with ``--fix``."""
    parser = argparse.ArgumentParser(prog="lint", description=lint.__doc__)
    parser.add_argument(
        "--fix",
        action="store_true",
        help="apply safe lint fixes and reformat the files",
    )
    args = parser.parse_args(argv)

    if args.fix:
        # --exit-zero: the final check reports only what is left after formatting.
        statuses = [
            run_tool("ruff", "check", "--fix", "--exit-zero"),
            run_tool("ruff", "format"),
            run_tool("ruff", "check"),
        ]
    else:
        statuses = [
            run_tool("ruff", "check"),
            run_tool("ruff", "format", "--diff"),
        ]

    return 1 if any(statuses) else 0


def typecheck(argv: list[str] | None = None) -> int:
    """Type-check for every supported platform; extra arguments go to mypy."""
    extra = sys.argv[1:] if argv is None else argv
    statuses = [
        run_tool(
            "mypy",
            "--platform",
            platform,
            "--cache-dir",
            f".mypy_cache/{platform}",
            *extra,
        )
        for platform in PLATFORMS
    ]
    return 1 if any(statuses) else 0
