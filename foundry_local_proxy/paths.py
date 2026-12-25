"""Where the package finds its own files, and where it keeps what it writes.

Every other module asks here, so that none of them assumes a source checkout.
"""

import argparse
from collections.abc import Mapping
import os
from pathlib import Path
from tempfile import TemporaryDirectory

APPLICATION = "foundry-local-proxy"

# Where the operator wants files kept. The command-line flags set the same
# variables, so that the proxy process, which gets no flags, inherits them.
STATE_VARIABLE = "FOUNDRY_PROXY_STATE_DIR"
RUNTIME_VARIABLE = "FOUNDRY_PROXY_RUNTIME_DIR"

_PACKAGE = Path(__file__).resolve().parent

# Read-only files that ship in the wheel. The template is compiled from main.bicep
# and foundry-models.json, because only the Bicep compiler can read those.
TEMPLATE = _PACKAGE / "data" / "main.json"
MODELS = _PACKAGE / "data" / "foundry-models.json"
POLICY = _PACKAGE / "data" / "litellm.policy.yaml"

# The proxy process runs here. LiteLLM puts both the working directory and the
# directory two levels above it on sys.path, so a directory that the user
# happens to start from could otherwise supply modules to the proxy.
IMPORT_ROOT = _PACKAGE.parent


def _is_checkout(directory: Path) -> bool:
    """Tell this project's source tree from a site-packages directory.

    Some wheels wrongly install their pyproject.toml there, so check its name.
    """
    try:
        text = (directory / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return False
    return f'name = "{APPLICATION}"' in text.splitlines()


def user_state_directory(
    environment: Mapping[str, str], home: Path, *, windows: bool
) -> Path:
    """Return the per-user directory for an installed copy's state."""
    if windows:
        configured = environment.get("LOCALAPPDATA", "")
        fallback = home / "AppData" / "Local"
    else:
        configured = environment.get("XDG_STATE_HOME", "")
        fallback = home / ".local" / "state"

    # The XDG specification says to ignore a relative path.
    base = Path(configured) if os.path.isabs(configured) else fallback

    # Private files refuse to pass through a link, but a linked home is common.
    return base.resolve() / APPLICATION


def _configured(variable: str) -> Path | None:
    """Return the directory that a variable names, or None if it is unset.

    A relative path would depend on where each command was started, so that
    "configure" and "start" could silently use different keys.
    """
    value = os.environ.get(variable)
    if not value:
        return None
    if not os.path.isabs(value):
        raise ValueError(f"{variable} must be an absolute path.")

    # Private files refuse to pass through a link; the operator may still use one.
    return Path(value).resolve()


def state_root(import_root: Path = IMPORT_ROOT) -> Path:
    """Return the directory that holds keys, snapshots, journals and telemetry.

    Without a setting, a checkout keeps them in its own ignored directories. An
    installed copy must not write next to its code, which an upgrade replaces.
    """
    if (configured := _configured(STATE_VARIABLE)) is not None:
        return configured
    if _is_checkout(import_root):
        return import_root
    return user_state_directory(os.environ, Path.home(), windows=os.name == "nt")


def secrets() -> Path:
    """Return the directory of the saved credentials and the proxy key."""
    return state_root() / ".secrets"


def telemetry() -> Path:
    """Return the directory of recorded telemetry and its reports."""
    return state_root() / ".local" / "telemetry"


def runtime_directory(prefix: str) -> TemporaryDirectory[str]:
    """Create a private directory for files that only matter to this process.

    It is in the system's temporary directory unless another one is configured,
    for example a container's only writable tmpfs.
    """
    parent = _configured(RUNTIME_VARIABLE)
    if parent is not None:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return TemporaryDirectory(prefix=prefix, dir=parent)


# --- Command-line settings ----------------------------------------------------


def _directory(value: str) -> Path:
    """Read a directory flag, relative to where the command was started."""
    if not value:
        raise argparse.ArgumentTypeError("must not be empty")
    return Path(value).expanduser().absolute()


def command_help(parser: argparse.ArgumentParser) -> dict[str, str]:
    """Return a parser's subcommands with their one-line descriptions."""
    (commands,) = (
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    return {choice.dest: choice.help or "" for choice in commands._choices_actions}


def add_state_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--state-dir",
        type=_directory,
        metavar="DIR",
        help=f"keep keys and other lasting files here (default: ${STATE_VARIABLE})",
    )


def add_runtime_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--runtime-dir",
        type=_directory,
        metavar="DIR",
        help=(
            "keep files that are deleted on exit here "
            f"(default: ${RUNTIME_VARIABLE}, or the system's temporary directory)"
        ),
    )


def apply_arguments(args: argparse.Namespace) -> None:
    """Let the flags override the variables, and check whichever is in force."""
    settings = (("state_dir", STATE_VARIABLE), ("runtime_dir", RUNTIME_VARIABLE))
    for argument, variable in settings:
        directory = getattr(args, argument, None)
        if directory is not None:
            os.environ[variable] = str(directory)
        _configured(variable)
