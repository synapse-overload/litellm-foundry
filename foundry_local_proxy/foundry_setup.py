"""The setup command: configure the proxy on this machine.

The questions and the command-line flags both produce a Plan, and ``apply``
carries it out, so that an automated installation does exactly what the
interactive one does.
"""

import argparse
from dataclasses import dataclass
from pathlib import Path
import sys

from . import (
    foundry_account,
    foundry_deployments,
    foundry_firewall,
    foundry_keys,
    foundry_sync,
    paths,
    proxy,
    settings,
    system_state,
)
from .foundry_account import Target
from .foundry_azure import FoundryError
from .private_files import atomic_write
from .upstream_credentials import responses_endpoint, valid_key

MAX_KEY_LENGTH = 1024

ACCOUNT_FLAGS = ("subscription", "resource_group", "name", "firewall")
OFFLINE_FLAGS = ("endpoint", "key_file", "snapshot")


@dataclass(frozen=True)
class Plan:
    """What to configure from an account that this machine can read."""

    target: Target
    port: int
    update_firewall: bool
    old_ip: str | None = None


@dataclass(frozen=True)
class OfflinePlan:
    """What to configure without an Azure sign-in on this machine."""

    endpoint: str
    key_file: str
    snapshot: Path
    port: int


def setup(args: argparse.Namespace) -> None:
    """Collect the choices, then configure this machine."""
    system_state.require_root()

    if args.non_interactive or _is_offline(args):
        plan = plan_from_flags(args)
    else:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise FoundryError(
                "Setup asks questions and needs a terminal. "
                "Use --non-interactive with the flags instead."
            )
        # Imported here: an automated installation needs no terminal library.
        from . import foundry_setup_screens

        chosen = foundry_setup_screens.ask(args)
        if chosen is None:
            print("Setup cancelled; nothing was changed.")
            return
        plan = chosen

    check_port(plan.port)
    if isinstance(plan, OfflinePlan):
        apply_offline(plan)
    else:
        apply(plan)


# --- Choices from flags -------------------------------------------------------


def _is_offline(args: argparse.Namespace) -> bool:
    return any(getattr(args, name) is not None for name in OFFLINE_FLAGS)


def plan_from_flags(args: argparse.Namespace) -> Plan | OfflinePlan:
    """Build the plan from flags alone, naming every missing one at once."""
    offline = _is_offline(args)
    required = (*(OFFLINE_FLAGS if offline else ACCOUNT_FLAGS), "port")

    if missing := [name for name in required if getattr(args, name) is None]:
        raise FoundryError(f"Missing required flags: {_flags(missing)}.")

    unused = [
        name for name in (*ACCOUNT_FLAGS, "old_ip") if getattr(args, name) is not None
    ]
    if offline and unused:
        raise FoundryError(
            f"{_flags(unused)} cannot be combined with a setup without Azure sign-in."
        )

    if offline:
        return OfflinePlan(args.endpoint, args.key_file, args.snapshot, args.port)

    update_firewall = args.firewall == "update"
    if args.old_ip is not None and not update_firewall:
        raise FoundryError("--old-ip needs --firewall update.")

    target = foundry_account.resolve_target(args)
    return Plan(target, args.port, update_firewall, args.old_ip)


def _flags(names: list[str]) -> str:
    return ", ".join(f"--{name.replace('_', '-')}" for name in names)


def port_value(value: str) -> int:
    """Check a port given by the user."""
    try:
        port = int(value)
    except ValueError:
        port = 0

    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("must be a number between 1 and 65535")
    return port


def check_port(port: int) -> None:
    """Refuse a port that another program is using.

    The proxy that an earlier setup configured may be the one using it.
    """
    try:
        if settings.settings_path().exists() and settings.saved_port() == port:
            return
    except ValueError:
        pass  # Setup is what repairs damaged settings.

    try:
        proxy.launch_port(port)
    except ValueError:
        raise FoundryError(
            f"Port {port} is not available on this machine; choose another one."
        ) from None


# --- Configuration ------------------------------------------------------------


def apply(plan: Plan) -> None:
    """Configure the proxy for an account, changing Azure last and only if asked.

    Everything here can be repeated, so after a failure setup is simply rerun.
    """
    target = plan.target
    with foundry_keys.credential_update():
        foundry_keys.refresh_target(target)

    flags = argparse.Namespace(
        subscription=target.subscription,
        resource_group=target.resource_group,
        name=target.name,
    )
    foundry_sync.sync_deployments(flags)
    _save_local(plan.port)

    if plan.update_firewall:
        try:
            address = foundry_firewall.update(
                paths.state_root(),
                target.subscription,
                target.resource_group,
                target.name,
                old_ip=plan.old_ip,
                keep_existing=plan.old_ip is None,
            )
        except (FoundryError, OSError) as error:
            raise FoundryError(
                "Everything except the Azure firewall is configured. Fix this "
                "problem, then run 'foundry-local-proxy firewall --keep-existing': "
                f"{error}"
            ) from None
        print(f"The Azure firewall admits this machine's address, {address}.")

    _report(plan.port)


def apply_offline(plan: OfflinePlan) -> None:
    """Configure the proxy from files, without contacting Azure."""
    try:
        endpoint = responses_endpoint(plan.endpoint)
        text = plan.snapshot.read_text(encoding="utf-8")
        foundry_deployments.check_snapshot_text(text, endpoint)
    except (OSError, ValueError) as error:
        raise FoundryError(f"Cannot use the endpoint or snapshot: {error}") from None

    key = read_key(plan.key_file)

    with foundry_keys.credential_update():
        atomic_write(
            foundry_deployments.snapshot_path(paths.state_root(), endpoint), text
        )
        foundry_keys.publish_credentials(None, endpoint, key)
    _save_local(plan.port)
    _report(plan.port)


def read_key(source: str) -> str:
    """Read the Azure key from a file, or from standard input for "-".

    It is never a flag, because every user of the machine can list those.
    """
    try:
        if source == "-":
            text = sys.stdin.read(MAX_KEY_LENGTH)
        else:
            with Path(source).open(encoding="utf-8") as stream:
                text = stream.read(MAX_KEY_LENGTH)
    except OSError, ValueError:
        raise FoundryError("Cannot read the key file.") from None

    key = text.strip()
    if not valid_key(key):
        raise FoundryError("The key file must hold one key and nothing else.")
    return key


def _save_local(port: int) -> None:
    settings.save(port=port)
    try:
        proxy.proxy_key(proxy.default_key_path(), create=True)
    except ValueError as error:
        raise FoundryError(str(error)) from None


def _report(port: int) -> None:
    program = "foundry-local-proxy"
    if system_state.in_use():
        print("\nStarting the service; this can take a minute...", flush=True)
        started = system_state.restart_service()
        print(
            f"Setup is complete. The proxy {'listens' if started else 'will listen'} "
            f"on {proxy.base_url(port)}."
        )
        if not started:
            print(f"systemd is not running here; start it with '{program} start'.")
        print(
            "Everyone who should use it needs to join the group "
            f"{system_state.CLIENT_GROUP} and sign in again, and then runs "
            f"'{program} configure' to add the models to Copilot CLI."
        )
        return

    print(
        f"\nSetup is complete. The proxy will listen on {proxy.base_url(port)}.\n"
        f"Its files are in {paths.state_root()}; clients authenticate with the "
        "key in .secrets/proxy.key there.\n"
        "Start it with 'foundry-local-proxy start', then add the models to "
        "Copilot CLI with 'foundry-local-proxy configure'."
    )


# --- Command line -------------------------------------------------------------


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the flags, apart from the account flags shared by commands."""
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="ask nothing; requires the account flags, --port and --firewall",
    )
    parser.add_argument(
        "--port", type=port_value, help="loopback port for the proxy to listen on"
    )
    parser.add_argument(
        "--firewall",
        choices=("update", "keep"),
        help="add this machine's public IPv4 to the account's firewall, or leave it",
    )
    parser.add_argument(
        "--old-ip", help="replace this earlier address of the machine's firewall rule"
    )

    offline = parser.add_argument_group(
        "setup without an Azure sign-in",
        "Give these three and --port instead of the account flags.",
    )
    offline.add_argument("--endpoint", help="HTTPS address of the Foundry resource")
    offline.add_argument(
        "--key-file", metavar="FILE", help='file with the Azure key; "-" reads stdin'
    )
    offline.add_argument(
        "--snapshot",
        type=Path,
        metavar="FILE",
        help="deployment snapshot synced on another machine",
    )
