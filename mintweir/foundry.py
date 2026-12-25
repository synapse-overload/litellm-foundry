"""Select a Foundry account, deploy, manage keys, or inspect deployments and quotas."""

import argparse
import sys

from . import (
    foundry_account,
    foundry_deploy,
    foundry_firewall,
    foundry_keys,
    foundry_login,
    foundry_quotas,
    foundry_setup,
    foundry_sync,
    paths,
    system_state,
)
from .foundry_azure import FoundryError


def firewall(args: argparse.Namespace) -> None:
    """Point the managed firewall rule at a new public IP."""
    target = foundry_account.resolve_target(args)
    ip = foundry_firewall.update(
        paths.state_root(),
        target.subscription,
        target.resource_group,
        target.name,
        public_ip=args.public_ip,
        old_ip=args.old_ip,
        keep_existing=args.keep_existing,
    )
    print(f"Confirmed firewall IP for {target}: {ip}")


def add_target_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the common account flags on a management subcommand."""
    parser.add_argument("--subscription", help="Azure subscription ID or name")
    parser.add_argument("--resource-group", help="Azure resource group")
    parser.add_argument(
        "--name", type=foundry_account.name_value, help="Foundry account name"
    )


def command_help(program: str) -> dict[str, str]:
    """Return each command with its one-line description."""
    return paths.command_help(parser(program))


def parser(program: str = "foundry") -> argparse.ArgumentParser:
    """Build the command line for the account commands."""
    root = argparse.ArgumentParser(prog=program, description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)

    # Creation order is the order in --help.
    setup_parser = commands.add_parser(
        "setup", help="configure the proxy on this machine, step by step or by flags"
    )
    login_parser = commands.add_parser("login", help="sign in to Azure")
    logout_parser = commands.add_parser(
        "logout", help="remove the Azure sign-in saved by login"
    )
    deployment = commands.add_parser(
        "deploy", help="create a resource group and deploy the account template"
    )
    selection = commands.add_parser(
        "target", help="show or select the Foundry account to use"
    )
    credentials_parser = commands.add_parser(
        "credentials", help="refresh local credentials without rotation"
    )
    rotation = commands.add_parser(
        "rotate-key", help="regenerate one shared upstream Azure key"
    )
    quota_parser = commands.add_parser(
        "quotas", help="list and filter regional quota meters"
    )
    firewall_parser = commands.add_parser(
        "firewall", help="replace only the managed public IP rule"
    )
    firewall_parser.add_argument(
        "--public-ip", help="new public IPv4 (default: discover via ipify.org)"
    )
    previous = firewall_parser.add_mutually_exclusive_group()
    previous.add_argument(
        "--old-ip", help="existing host rule to explicitly adopt if none is managed"
    )
    previous.add_argument(
        "--keep-existing",
        action="store_true",
        help="add a rule for this machine next to those of other machines",
    )
    sync = commands.add_parser(
        "sync-deployments", help="read Azure deployment metadata for the local proxy"
    )
    render = commands.add_parser(
        "render-config", help="sync an Azure account and print key-free LiteLLM YAML"
    )

    # Every command that acts on one account takes the same flags. "quotas" only
    # needs a subscription.
    for command in (
        setup_parser,
        deployment,
        selection,
        credentials_parser,
        rotation,
        firewall_parser,
        sync,
        render,
    ):
        add_target_arguments(command)

    for command in commands.choices.values():
        paths.add_state_argument(command)

    foundry_setup.add_arguments(setup_parser)
    _add_login_arguments(login_parser)
    _add_deploy_arguments(deployment)
    _add_key_arguments(credentials_parser, rotation)
    _add_quota_arguments(quota_parser)

    setup_parser.set_defaults(handler=foundry_setup.setup)
    login_parser.set_defaults(handler=foundry_login.login)
    logout_parser.set_defaults(handler=foundry_login.logout)
    deployment.set_defaults(handler=foundry_deploy.deploy)
    selection.set_defaults(handler=foundry_keys.target_command)
    credentials_parser.set_defaults(handler=foundry_keys.credentials)
    rotation.set_defaults(handler=foundry_keys.rotate_key)
    quota_parser.set_defaults(handler=foundry_quotas.quotas)
    firewall_parser.set_defaults(handler=firewall)
    sync.set_defaults(handler=foundry_sync.sync_deployments)
    render.set_defaults(handler=foundry_sync.render_config)
    return root


def _add_login_arguments(login_parser: argparse.ArgumentParser) -> None:
    login_parser.add_argument(
        "--method",
        choices=foundry_login.METHODS,
        default=foundry_login.METHODS[0],
        help=(
            "device-code: enter a code in a browser on any device (default); "
            "browser: open one on this machine, also for security keys and "
            "single sign-on; managed-identity: use this Azure machine's own"
        ),
    )
    login_parser.add_argument(
        "--tenant",
        type=foundry_login.tenant_value,
        default=foundry_login.DEFAULT_TENANT,
        help="tenant ID or domain (default: your own organization's)",
    )


def _add_deploy_arguments(deployment: argparse.ArgumentParser) -> None:
    deployment.add_argument("--location", default=foundry_deploy.DEFAULT_LOCATION)

    models = deployment.add_mutually_exclusive_group()
    models.add_argument(
        "--capacity",
        type=foundry_deploy.capacity_value,
        help="deploy all four models at a fixed capacity",
    )
    models.add_argument(
        "--max-quota",
        action="store_true",
        help=(
            "deploy all four models at their largest preflighted capacity "
            "(default: no models)"
        ),
    )

    deployment.add_argument(
        "--public-ip", help="public IPv4 (otherwise discovered via ipify.org)"
    )
    deployment.add_argument(
        "--allow-existing-account",
        action="store_true",
        help=(
            "allow redeploying an explicitly named account and replacing its "
            "access settings"
        ),
    )


def _add_key_arguments(
    credentials_parser: argparse.ArgumentParser, rotation: argparse.ArgumentParser
) -> None:
    credentials_parser.add_argument(
        "--slot",
        choices=foundry_keys.SLOTS,
        help="key to save (default: keep matching local slot, otherwise key1)",
    )
    rotation.add_argument(
        "--slot",
        choices=foundry_keys.SLOTS,
        required=True,
        help="shared Azure key slot to invalidate for all consumers",
    )
    rotation.add_argument(
        "--yes",
        action="store_true",
        help="acknowledge impact on all consumers of the slot",
    )


def _add_quota_arguments(quota_parser: argparse.ArgumentParser) -> None:
    quota_parser.add_argument(
        "--subscription", help="Azure subscription (defaults to selected target)"
    )
    quota_parser.add_argument(
        "--region", action="append", help="Azure region; repeat to select multiple"
    )
    quota_parser.add_argument(
        "--model", action="append", help="model name; repeat to select multiple"
    )
    quota_parser.add_argument(
        "--deployment-type",
        action="append",
        help="meter type; repeat to select multiple",
    )
    quota_parser.add_argument("--include-zero", action="store_true")
    quota_parser.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON"
    )


def main(argv: list[str] | None = None, *, program: str = "foundry") -> int:
    command_line = parser(program)
    args = command_line.parse_args(argv)

    try:
        paths.apply_arguments(args)
    except ValueError as error:
        command_line.error(str(error))

    try:
        args.handler(args)
    except (FoundryError, OSError) as error:
        if isinstance(error, PermissionError) and system_state.in_use():
            error = PermissionError(system_state.NEEDS_ROOT)
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
