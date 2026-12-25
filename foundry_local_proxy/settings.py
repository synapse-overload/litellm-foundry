"""The few choices that setup saves for the commands and the service."""

import json
from pathlib import Path

from . import paths
from .private_files import _reject_links, atomic_write

DEFAULT_PORT = 4000


def settings_path() -> Path:
    return paths.state_root() / ".local" / "settings.json"


def saved_port() -> int:
    """Return the port that setup saved, or the default.

    A damaged file is an error: silently serving on another port would leave
    the configured clients without a proxy.
    """
    path = settings_path()
    try:
        _reject_links(path)
        port = json.loads(path.read_text(encoding="utf-8"))["port"]
    except FileNotFoundError:
        return DEFAULT_PORT
    except KeyError, TypeError, ValueError:
        port = None

    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError(f"Invalid settings in {path}; run 'foundry setup' again.")
    return port


def save_port(port: int) -> None:
    atomic_write(settings_path(), json.dumps({"port": port}) + "\n")
