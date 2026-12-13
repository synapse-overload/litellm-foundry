"""Normalize Foundry URLs and read legacy credentials without executing them."""

import re
import shlex
from urllib.parse import urlsplit


BASE_VAR = "AZURE_OPENAI_BASE_URL"
KEY_VAR = "AZURE_OPENAI_API_KEY"


def responses_endpoint(endpoint):
    """Canonical Responses API base URL; distinct hosts and nondefault ports stay distinct."""
    try:
        if not isinstance(endpoint, str):
            raise ValueError
        url = urlsplit(endpoint)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.query or url.fragment or url.path.rstrip("/") not in ("", "/openai/v1")):
            raise ValueError
        port = url.port
    except ValueError:
        raise ValueError("Expected an HTTPS Foundry resource URL, optionally ending in /openai/v1.") from None
    host = f"[{url.hostname}]" if url.netloc.startswith("[") else url.hostname
    authority = host if port in (None, 443) else f"{host}:{port}"
    return f"https://{authority}/openai/v1"


def legacy_pair(path):
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if path.suffix == ".ps1":
            match = re.fullmatch(r"\s*\$env:(\w+)\s*=\s*'((?:[^']|'')*)'\s*", line)
            if match and match[1] in (BASE_VAR, KEY_VAR):
                values[match[1]] = match[2].replace("''", "'")
        elif line.startswith((f"export {BASE_VAR}=", f"export {KEY_VAR}=")):
            words = shlex.split(line)
            if len(words) == 2:
                name, _, value = words[1].partition("=")
                values[name] = value
    return values.get(BASE_VAR), values.get(KEY_VAR)
