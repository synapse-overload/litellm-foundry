#!/usr/bin/env python3
"""Select a Foundry account, deploy, manage keys, or inspect deployments and quotas."""

import argparse
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from . import (
        foundry_account,
        foundry_deploy,
        foundry_firewall,
        foundry_keys,
        foundry_quotas,
        foundry_sync,
        paths,
    )
    from .foundry_azure import FoundryError
else:
    # Run directly from the package directory, without the package.
    import foundry_account
    from foundry_azure import FoundryError
    import foundry_deploy
    import foundry_firewall
    import foundry_keys
    import foundry_quotas
    import foundry_sync
    import paths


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
    )
    print(f"Confirmed firewall IP for {target}: {ip}")


def add_target_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the common account flags on a management subcommand."""
    parser.add_argument("--subscription", help="Azure subscription ID or name")
    parser.add_argument("--resource-group", help="Azure resource group")
    parser.add_argument(
        "--name", type=foundry_account.name_value, help="Foundry account name"
    )


def parser() -> argparse.ArgumentParser:
    """Build the ``foundry`` command line."""
    root = argparse.ArgumentParser(prog="foundry", description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)

    # Creation order is the order in --help.
    deployment = commands.add_parser(
        "deploy", help="create a resource group and deploy main.bicep"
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
    firewall_parser.add_argument(
        "--old-ip", help="existing host rule to explicitly adopt if none is managed"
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
    paths.add_runtime_argument(deployment)

    _add_deploy_arguments(deployment)
    _add_key_arguments(credentials_parser, rotation)
    _add_quota_arguments(quota_parser)

    deployment.set_defaults(handler=foundry_deploy.deploy)
    selection.set_defaults(handler=foundry_keys.target_command)
    credentials_parser.set_defaults(handler=foundry_keys.credentials)
    rotation.set_defaults(handler=foundry_keys.rotate_key)
    quota_parser.set_defaults(handler=foundry_quotas.quotas)
    firewall_parser.set_defaults(handler=firewall)
    sync.set_defaults(handler=foundry_sync.sync_deployments)
    render.set_defaults(handler=foundry_sync.render_config)
    return root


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


def main(argv: list[str] | None = None) -> int:
    command_line = parser()
    args = command_line.parse_args(argv)

    try:
        paths.apply_arguments(args)
    except ValueError as error:
        command_line.error(str(error))

    try:
        args.handler(args)
    except (FoundryError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
