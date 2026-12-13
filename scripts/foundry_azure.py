"""Azure CLI transport and IP discovery for Foundry account operations."""

import ipaddress
import json
import os
import shutil
import subprocess
import urllib.request


class FoundryError(Exception):
    pass


def az(arguments, subscription, output="json"):
    """Run Azure CLI, suppressing all output from credential operations."""
    executable = shutil.which("az.cmd" if os.name == "nt" else "az")
    if not executable and os.name == "nt":
        executable = shutil.which("az.exe")
    if not executable:
        raise FoundryError("Azure CLI not found; install it and sign in first.")
    command = [executable, *arguments, "--subscription", subscription,
               "--output", output, "--only-show-errors"]
    if os.name == "nt" and executable.lower().endswith((".cmd", ".bat")):
        # cmd expands percent and exclamation sequences even inside quotes.
        if any(any(char in arg for char in '"%!\r\n') for arg in command):
            raise FoundryError("Azure CLI arguments contain unsafe Windows shell characters.")
        command = (subprocess.list2cmdline([os.environ.get("COMSPEC", "cmd.exe")])
                   + ' /d /v:off /s /c "' + " ".join(f'"{arg}"' for arg in command) + '"')
    sensitive = arguments[:3] in (["cognitiveservices", "account", "keys"],
                                   ["cognitiveservices", "account", "show"])
    env = (dict(os.environ, AZURE_LOGGING_ENABLE_LOG_FILE="no", AZURE_CORE_LOG_LEVEL="error",
                AZURE_CORE_COLLECT_TELEMETRY="no") if sensitive else None)
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", check=False, env=env)
    except OSError:
        raise FoundryError("Could not start Azure CLI.") from None
    if result.returncode:
        if sensitive:
            raise FoundryError("Azure CLI account or key request failed; check sign-in and permissions.")
        operation = []
        for argument in arguments:
            if argument.startswith("--"):
                break
            operation.append(argument)
        detail = result.stderr.strip()
        raise FoundryError(f"Azure CLI operation az {' '.join(operation)} failed"
                           + (f": {detail}" if detail else "."))
    if output == "none":
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise FoundryError("Azure CLI returned invalid JSON.") from None


def ipv4(value, *, public=False):
    try:
        address = ipaddress.IPv4Address(value.strip())
        if public and (not address.is_global or address.is_multicast or address.is_reserved):
            raise ValueError
        return str(address)
    except (AttributeError, ValueError):
        raise FoundryError("A globally routable public IPv4 address is required." if public else
                           "A valid IPv4 host address is required.") from None


def egress_ip(value=None, *, public=False):
    if value is None:
        try:
            with urllib.request.urlopen("https://api.ipify.org", timeout=10) as response:
                value = response.read(128).decode("ascii")
        except (OSError, UnicodeError):
            raise FoundryError("Could not discover public IP; specify --public-ip.") from None
    return ipv4(value, public=public)
