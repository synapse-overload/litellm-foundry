"""The few choices, none of them secret, that the commands share.

Users of a system-wide proxy cannot read the credentials, so the endpoint is
repeated here: it tells them which deployment snapshot belongs to the proxy.
"""

import json
from pathlib import Path
from typing import Any

from . import paths
from .private_files import _reject_links, atomic_write

# High enough to stay clear of the ports that other software commonly uses.
DEFAULT_PORT = 55555


def settings_path() -> Path:
    return paths.state_root() / ".local" / "settings.json"


def _read() -> dict[str, Any]:
    """Return the saved settings, or none if nothing was saved.

    A damaged file is an error: silently serving on another port would leave
    the configured clients without a proxy.
    """
    path = settings_path()
    try:
        _reject_links(path)
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        data = None

    if not isinstance(data, dict):
        raise _invalid()
    return data


def _invalid() -> ValueError:
    return ValueError(
        f"Invalid settings in {settings_path()}; run 'mintweir setup' again."
    )


def saved_port() -> int:
    """Return the port that setup saved, or the default."""
    port = _read().get("port", DEFAULT_PORT)
    if type(port) is not int or not 1 <= port <= 65535:
        raise _invalid()
    return port


def saved_endpoint() -> str:
    """Return the endpoint of the account that the proxy uses."""
    endpoint = _read().get("endpoint")
    if not isinstance(endpoint, str):
        raise _invalid()
    return endpoint


def save(**changes: int | str) -> None:
    """Change some settings and keep the others, replacing a damaged file."""
    try:
        current = _read()
    except ValueError:
        current = {}
    atomic_write(settings_path(), json.dumps(current | changes) + "\n")
