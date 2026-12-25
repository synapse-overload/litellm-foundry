"""The questions that ``foundry setup`` asks in a terminal.

Each screen is skipped when a flag, or the account itself, already answers it.
Nothing is changed here, except that a missing Azure sign-in is saved: the
answers become a Plan that the caller applies.
"""

import argparse
from collections.abc import Sequence
from typing import override

from prompt_toolkit.document import Document
from prompt_toolkit.shortcuts import input_dialog, radiolist_dialog, yes_no_dialog
from prompt_toolkit.validation import ValidationError, Validator

from . import (
    foundry_account,
    foundry_azure,
    foundry_firewall,
    foundry_login,
    settings,
)
from .foundry_account import Target
from .foundry_azure import FoundryError
from .foundry_setup import Plan, check_port, port_value

TITLE = "Foundry proxy setup"

SIGN_IN_METHODS = (
    ("device-code", "Enter a code in a browser on any device (also over SSH)"),
    ("browser", "Open a browser on this machine (security keys, single sign-on)"),
    ("managed-identity", "Use the managed identity of this Azure machine"),
)


class Cancelled(Exception):
    """The user left a screen without answering."""


def ask(args: argparse.Namespace) -> Plan | None:
    """Ask whatever the flags leave open. Returns None if the user cancels."""
    try:
        subscriptions = _signed_in_subscriptions(args)
        target = _account(args, subscriptions)
        port = args.port or _port()
        update_firewall = _firewall(args, target)

        plan = Plan(target, port, update_firewall, args.old_ip)
        _confirm(plan)
    except Cancelled:
        return None
    return plan


# --- Screens ------------------------------------------------------------------


def _choose(text: str, options: Sequence[tuple[str, str]], default: str) -> str:
    """Let the user pick one of the (value, label) options."""
    answer = radiolist_dialog(
        title=TITLE,
        text=f"{text}\n\nArrow keys move, Enter selects, Tab reaches the buttons.",
        values=options,
        default=default,
        ok_text="Next",
    ).run()
    if answer is None:
        raise Cancelled
    return answer


def _progress(message: str) -> None:
    """Say what takes time while no screen is shown."""
    print(f"{message}...", flush=True)


def _signed_in_subscriptions(args: argparse.Namespace) -> list[tuple[str, str]]:
    """Return the usable subscriptions, offering to sign in if necessary."""
    _progress("Checking the Azure sign-in")
    try:
        return foundry_account.list_subscriptions()
    except foundry_login.SignInRequired:
        pass

    method = _choose(
        "How do you want to sign in to Azure?", SIGN_IN_METHODS, "device-code"
    )
    foundry_login.login(
        argparse.Namespace(method=method, tenant=foundry_login.DEFAULT_TENANT)
    )
    foundry_azure.forget_sign_in()

    _progress("Reading the subscriptions")
    return foundry_account.list_subscriptions()


def _account(args: argparse.Namespace, subscriptions: list[tuple[str, str]]) -> Target:
    """Return the account from the flags, or let the user pick one."""
    if args.name is not None and args.resource_group is not None and args.subscription:
        return foundry_account.resolve_target(args)

    if args.subscription:
        subscription = foundry_account.subscription_id(args.subscription)
    elif not subscriptions:
        raise FoundryError(
            "This sign-in has no enabled subscription. Sign in with another account, "
            "or name its organization: 'foundry-local-proxy login --tenant TENANT_ID'."
        )
    elif len(subscriptions) == 1:
        subscription = subscriptions[0][0]
    else:
        options = [(value, f"{name}  ({value})") for value, name in subscriptions]
        subscription = _choose(
            "Which subscription holds the Foundry account?", options, options[0][0]
        )

    _progress("Reading the Foundry accounts")
    accounts = {
        str(account): account
        for account in foundry_account.list_accounts(subscription)
        if args.name in (None, account.name)
        and (args.resource_group or account.resource_group).casefold()
        == account.resource_group.casefold()
    }
    if not accounts:
        raise FoundryError(
            "No matching Foundry account in this subscription. "
            "Create one with 'foundry-local-proxy deploy', then run setup again."
        )
    if len(accounts) == 1:
        return next(iter(accounts.values()))

    options = [
        (key, f"{account.name}  (resource group {account.resource_group})")
        for key, account in accounts.items()
    ]
    return accounts[_choose("Which Foundry account?", options, options[0][0])]


class _PortValidator(Validator):
    @override
    def validate(self, document: Document) -> None:
        try:
            check_port(port_value(document.text.strip()))
        except (argparse.ArgumentTypeError, FoundryError) as error:
            raise ValidationError(message=str(error)) from None


def _port() -> int:
    try:
        default = settings.saved_port()
    except ValueError:
        default = settings.DEFAULT_PORT

    answer = input_dialog(
        title=TITLE,
        text="Which port should the proxy listen on? Only this machine can reach it.",
        default=str(default),
        validator=_PortValidator(),
        ok_text="Next",
    ).run()
    if answer is None:
        raise Cancelled
    return port_value(answer.strip())


def _firewall(args: argparse.Namespace, target: Target) -> bool:
    """Decide whether to admit this machine, asking only if it is not yet."""
    if args.firewall == "keep":
        return False
    if args.firewall == "update" or args.old_ip is not None:
        return True

    _progress("Checking the account's firewall")
    try:
        address = foundry_azure.egress_ip()
    except FoundryError:
        print("Could not find this machine's public address; skipping the firewall.")
        return False
    if foundry_firewall.is_allowed(target, address):
        return False

    add: bool = yes_no_dialog(
        title=TITLE,
        text=(
            f"The account's firewall does not admit this machine ({address}).\n"
            "Add its address? The rules of other machines stay as they are."
        ),
    ).run()
    return add


def _confirm(plan: Plan) -> None:
    firewall = "add this machine's address" if plan.update_firewall else "no change"
    confirmed = yes_no_dialog(
        title=TITLE,
        text=(
            f"Account:         {plan.target.name}\n"
            f"Resource group:  {plan.target.resource_group}\n"
            f"Subscription:    {plan.target.subscription}\n"
            f"Port:            {plan.port}\n"
            f"Azure firewall:  {firewall}\n\n"
            "This saves the account's key on this machine. Continue?"
        ),
        yes_text="Set up",
        no_text="Cancel",
    ).run()
    if not confirmed:
        raise Cancelled
