"""Where the package finds its own files, and where it keeps what it writes.

Every other module asks here, so that none of them assumes a source checkout.
"""

from collections.abc import Mapping
import os
from pathlib import Path

APPLICATION = "foundry-local-proxy"

_PACKAGE = Path(__file__).resolve().parent

# Read-only files that ship in the wheel. They are paths, not importlib.resources
# streams: Azure CLI opens main.bicep itself, and Bicep then loads
# foundry-models.json from the same directory.
BICEP = _PACKAGE / "data" / "main.bicep"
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


def state_root(import_root: Path = IMPORT_ROOT) -> Path:
    """Return the directory that holds keys, snapshots, journals and telemetry.

    A checkout keeps them in its own ignored directories. An installed copy must
    not write next to its code, which an upgrade replaces.
    """
    if _is_checkout(import_root):
        return import_root
    return user_state_directory(os.environ, Path.home(), windows=os.name == "nt")


STATE_ROOT = state_root()
