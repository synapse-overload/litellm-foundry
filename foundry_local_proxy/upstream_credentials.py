"""The rules for upstream credentials, shared by the proxy and the commands.

Which files hold them, how each is read (legacy scripts are never executed),
and what a usable key and endpoint look like. Errors are plain ``OSError`` and
``ValueError``; each caller words them for its own user.
"""

from collections.abc import Iterable
import json
from pathlib import Path
import re
import shlex
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING or __package__:
    from .private_files import _reject_links
else:
    # Run directly from the package directory, without the package.
    from private_files import _reject_links

BASE_VAR = "AZURE_OPENAI_BASE_URL"
KEY_VAR = "AZURE_OPENAI_API_KEY"

# The files kept in the state directory's .secrets, in order of preference. The
# commands write only the first; older versions left the scripts behind.
SAVED_FILE = "foundry.json"
LEGACY_FILES = ("foundry.env.ps1", "foundry.env.sh")


def valid_key(key: object) -> bool:
    """Whether a value looks like an API key: nonempty text without whitespace."""
    return isinstance(key, str) and bool(key) and not any(c.isspace() for c in key)


def saved_credentials(directory: Path, names: Iterable[str]) -> dict[str, Any] | None:
    """Read the first of these files that exists, or return None.

    These are files this project manages, so a link in their place is refused
    even when it leads nowhere: it could supply someone else's endpoint.
    """
    for name in names:
        path = directory / name
        try:
            _reject_links(path)
            return read_credentials(path)
        except FileNotFoundError:
            continue
    return None


def read_credentials(path: Path) -> dict[str, Any]:
    """Read a credentials file; ``endpoint`` and ``api_key`` are still unchecked."""
    if path.suffix in (".ps1", ".sh"):
        endpoint, key = legacy_pair(path)
        return {"endpoint": endpoint, "api_key": key}

    if path.suffix != ".json":
        raise ValueError("Expected a credentials JSON or legacy .ps1/.sh file.")

    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(
            "Expected a credentials JSON object with endpoint and api_key."
        )
    return data


def responses_endpoint(endpoint: object) -> str:
    """Return the canonical Responses API base URL.

    Distinct hosts and nondefault ports stay distinct.
    """
    try:
        if not isinstance(endpoint, str):
            raise ValueError

        url = urlsplit(endpoint)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
            or url.path.rstrip("/") not in ("", "/openai/v1")
        ):
            raise ValueError

        port = url.port  # Reading an invalid port raises ValueError.
    except ValueError:
        raise ValueError(
            "Expected an HTTPS Foundry resource URL, optionally ending in /openai/v1."
        ) from None

    # IPv6 hosts need their brackets back.
    host = f"[{url.hostname}]" if url.netloc.startswith("[") else url.hostname
    authority = host if port in (None, 443) else f"{host}:{port}"
    return f"https://{authority}/openai/v1"


def legacy_pair(path: Path) -> tuple[str | None, str | None]:
    """Read the (endpoint, key) assignments from a .ps1 or .sh credentials file."""
    parse = _powershell_assignment if path.suffix == ".ps1" else _shell_assignment
    values = {}

    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if assignment := parse(line):
            name, value = assignment
            values[name] = value

    return values.get(BASE_VAR), values.get(KEY_VAR)


def _powershell_assignment(line: str) -> tuple[str, str] | None:
    """Parse ``$env:NAME = 'value'`` for the two credential variables."""
    match = re.fullmatch(r"\s*\$env:(\w+)\s*=\s*'((?:[^']|'')*)'\s*", line)
    if not match or match[1] not in (BASE_VAR, KEY_VAR):
        return None

    # PowerShell writes a quote inside a single-quoted string as two quotes.
    return match[1], match[2].replace("''", "'")


def _shell_assignment(line: str) -> tuple[str, str] | None:
    """Parse ``export NAME=value`` for the two credential variables."""
    if not line.startswith((f"export {BASE_VAR}=", f"export {KEY_VAR}=")):
        return None

    words = shlex.split(line)
    if len(words) != 2:
        return None

    name, _, value = words[1].partition("=")
    return name, value
