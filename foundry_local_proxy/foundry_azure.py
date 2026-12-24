"""Azure CLI transport and IP discovery for Foundry account operations."""

import ipaddress
import json
import os
import re
import shutil
import subprocess
from typing import Any, NamedTuple
import urllib.request

# These commands return keys or account details, so their errors are not echoed.
SENSITIVE_COMMANDS = (
    ["cognitiveservices", "account", "keys"],
    ["cognitiveservices", "account", "show"],
)

# Limits for reading error codes out of a failed command's output.
MAX_ERROR_OUTPUT = 65536
MAX_ERROR_MESSAGE = 500
MAX_ERROR_ENTRIES = 20
MAX_ERROR_DEPTH = 8
ERROR_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_.]{1,79}")
PARENTHESIZED_CODE = re.compile(
    r"\s*(?:ERROR:\s*)?(?:Exception Details:\s*)?"
    r"\((?P<code>[A-Za-z][A-Za-z0-9_.]{1,79})\)(?:\s+(?P<message>.*))?$"
)
CODE_LINE = re.compile(r"\s*Code:\s*(?P<code>[A-Za-z][A-Za-z0-9_.]{1,79})\s*$")
MESSAGE_LINE = re.compile(r"\s*Message:\s*(?P<message>.*)$")

# cmd.exe expands percent and exclamation sequences even inside quotes.
UNSAFE_CMD_CHARACTERS = '"%!\r\n'


class FoundryError(Exception):
    """An operation failed, with a message that is safe to show to the user."""


class ErrorEntry(NamedTuple):
    """One service error read from Azure CLI's output: a code and its message."""

    code: str
    message: str = ""


class AzureError(FoundryError):
    """An Azure CLI command failed.

    ``entries`` holds the service error codes found in the output, outermost
    first, so callers can tell why without re-reading the raw output. The
    message is still the original one; callers that recognise the cause replace
    it, and the rest keep it.
    """

    def __init__(self, message: str, entries: tuple[ErrorEntry, ...] = ()) -> None:
        super().__init__(message)
        self.entries = entries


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
        raise AzureError(
            _failure_message(arguments, result.stderr),
            error_entries(result.stderr),
        )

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


def error_entries(stderr: str) -> tuple[ErrorEntry, ...]:
    """Read the service error codes out of Azure CLI's error output.

    Azure nests them: a ``DeploymentFailed`` wrapper can hold the
    ``InsufficientQuota`` that matters. The output comes in two shapes, and
    structured JSON wins when both appear because it cannot be confused by
    message text. Otherwise only strictly formatted lines count: ``(Code) ...``
    and ``Code: ...`` / ``Message: ...``. A code mentioned inside a sentence is
    never picked up. Entries are outermost first and de-duplicated by code.
    """
    stderr = stderr[:MAX_ERROR_OUTPUT]
    entries = _json_entries(stderr) or _line_entries(stderr)

    merged: dict[str, str] = {}
    for entry in entries:
        if not merged.get(entry.code):
            merged[entry.code] = entry.message[:MAX_ERROR_MESSAGE]

    return tuple(ErrorEntry(code, message) for code, message in merged.items())[
        :MAX_ERROR_ENTRIES
    ]


def _json_entries(output: str) -> list[ErrorEntry]:
    """Collect ``code``/``message`` pairs from JSON objects embedded in output."""
    decoder = json.JSONDecoder()
    entries: list[ErrorEntry] = []
    position = output.find("{")

    while position != -1:
        try:
            document, end = decoder.raw_decode(output, position)
        except ValueError:
            position = output.find("{", position + 1)
            continue

        _walk_error(document, entries, MAX_ERROR_DEPTH)
        position = output.find("{", end)

    return entries


def _walk_error(node: Any, entries: list[ErrorEntry], depth: int) -> None:
    """Read an error object and, to a bounded depth, the errors nested in it."""
    if depth <= 0 or not isinstance(node, dict):
        return

    code, message = node.get("code"), node.get("message")
    if isinstance(code, str) and ERROR_CODE.fullmatch(code):
        entries.append(ErrorEntry(code, message if isinstance(message, str) else ""))

    for key in ("error", "details", "innererror", "innerError"):
        child = node.get(key)
        for item in child if isinstance(child, list) else [child]:
            _walk_error(item, entries, depth - 1)


def _line_entries(output: str) -> list[ErrorEntry]:
    """Collect codes from ``(Code) message`` and ``Code:``/``Message:`` lines."""
    entries: list[ErrorEntry] = []

    for line in output.splitlines():
        if match := PARENTHESIZED_CODE.match(line):
            # A bare "(Code)" line has no message group.
            message = match["message"] or ""
            entries.append(ErrorEntry(match["code"], message.strip()))
        elif match := CODE_LINE.match(line):
            entries.append(ErrorEntry(match["code"]))
        elif (
            (match := MESSAGE_LINE.match(line)) and entries and not entries[-1].message
        ):
            entries[-1] = ErrorEntry(entries[-1].code, match["message"].strip())

    return entries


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


def egress_ip(value: str | None = None) -> str:
    """Validate ``value``, or discover this machine's public IPv4 when omitted.

    Azure sees clients by their public address, so a rule for a private one
    would lock all of them out.
    """
    if value is None:
        try:
            with urllib.request.urlopen("https://api.ipify.org", timeout=10) as reply:
                value = reply.read(128).decode("ascii")
        except (OSError, UnicodeError):
            raise FoundryError(
                "Could not discover public IP; specify --public-ip."
            ) from None

    return ipv4(value, public=True)
