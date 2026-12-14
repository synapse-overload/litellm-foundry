"""Azure CLI transport and IP discovery for Foundry account operations."""

import ipaddress
import json
import os
import shutil
import subprocess
from typing import Any
import urllib.request

# These commands return keys or account details, so their errors are not echoed.
SENSITIVE_COMMANDS = (
    ["cognitiveservices", "account", "keys"],
    ["cognitiveservices", "account", "show"],
)

# cmd.exe expands percent and exclamation sequences even inside quotes.
UNSAFE_CMD_CHARACTERS = '"%!\r\n'


class FoundryError(Exception):
    """An operation failed, with a message that is safe to show to the user."""


def az(arguments: list[str], subscription: str, output: str = "json") -> Any:
    """Run Azure CLI, suppressing all output from credential operations.

    Returns the decoded JSON response, or None when ``output`` is "none".
    """
    executable = _find_cli()
    command = _command_line(
        executable,
        [
            *arguments,
            "--subscription",
            subscription,
            "--output",
            output,
            "--only-show-errors",
        ],
    )
    sensitive = arguments[:3] in SENSITIVE_COMMANDS

    try:
        result = subprocess.run(  # noqa: UP022
            command,
            # Spelled out so that tests can assert nothing reaches the console.
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            env=_environment(sensitive=sensitive),
        )
    except OSError:
        raise FoundryError("Could not start Azure CLI.") from None

    if result.returncode:
        if sensitive:
            raise FoundryError(
                "Azure CLI account or key request failed; check sign-in and "
                "permissions."
            )
        raise FoundryError(_failure_message(arguments, result.stderr))

    if output == "none":
        return None

    try:
        return json.loads(result.stdout)
    except ValueError:
        raise FoundryError("Azure CLI returned invalid JSON.") from None


def _find_cli() -> str:
    executable = shutil.which("az.cmd" if os.name == "nt" else "az")
    if not executable and os.name == "nt":
        executable = shutil.which("az.exe")

    if not executable:
        raise FoundryError("Azure CLI not found; install it and sign in first.")
    return executable


def _command_line(executable: str, arguments: list[str]) -> str | list[str]:
    """Build the command, quoting it for cmd.exe when the CLI is a batch file."""
    command = [executable, *arguments]

    is_batch_file = executable.lower().endswith((".cmd", ".bat"))
    if os.name != "nt" or not is_batch_file:
        return command

    for argument in command:
        if any(character in argument for character in UNSAFE_CMD_CHARACTERS):
            raise FoundryError(
                "Azure CLI arguments contain unsafe Windows shell characters."
            )

    shell = subprocess.list2cmdline([os.environ.get("COMSPEC", "cmd.exe")])
    quoted = " ".join(f'"{argument}"' for argument in command)
    return f'{shell} /d /v:off /s /c "{quoted}"'


def _environment(*, sensitive: bool) -> dict[str, str] | None:
    """Turn off CLI logging and telemetry for sensitive commands.

    None means the child inherits this process's environment unchanged.
    """
    if not sensitive:
        return None

    return dict(
        os.environ,
        AZURE_LOGGING_ENABLE_LOG_FILE="no",
        AZURE_CORE_LOG_LEVEL="error",
        AZURE_CORE_COLLECT_TELEMETRY="no",
    )


def _failure_message(arguments: list[str], stderr: str) -> str:
    """Name the failed operation without echoing its option values."""
    operation = []
    for argument in arguments:
        if argument.startswith("--"):
            break
        operation.append(argument)

    message = f"Azure CLI operation az {' '.join(operation)} failed"
    detail = stderr.strip()
    return f"{message}: {detail}" if detail else f"{message}."


def ipv4(value: Any, *, public: bool = False) -> str:
    """Return ``value`` as a canonical IPv4 host address.

    With ``public``, the address must also be globally routable. Anything that
    is not a string holding an address raises FoundryError.
    """
    message = (
        "A globally routable public IPv4 address is required."
        if public
        else "A valid IPv4 host address is required."
    )

    try:
        address = ipaddress.IPv4Address(value.strip())
    except (AttributeError, ValueError):
        raise FoundryError(message) from None

    routable = address.is_global and not (address.is_multicast or address.is_reserved)
    if public and not routable:
        raise FoundryError(message)

    return str(address)


def egress_ip(value: str | None = None, *, public: bool = False) -> str:
    """Validate ``value``, or discover this machine's public IPv4 when omitted."""
    if value is None:
        try:
            with urllib.request.urlopen("https://api.ipify.org", timeout=10) as reply:
                value = reply.read(128).decode("ascii")
        except (OSError, UnicodeError):
            raise FoundryError(
                "Could not discover public IP; specify --public-ip."
            ) from None

    return ipv4(value, public=public)
