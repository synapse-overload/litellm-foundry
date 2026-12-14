"""Normalize Foundry URLs and read legacy credentials without executing them."""

from pathlib import Path
import re
import shlex
from urllib.parse import urlsplit

BASE_VAR = "AZURE_OPENAI_BASE_URL"
KEY_VAR = "AZURE_OPENAI_API_KEY"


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
