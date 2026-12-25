"""The single command that the packages install.

``foundry`` and ``proxy`` are too general for a system-wide command. This one
offers the subcommands of both; a checkout has all three.
"""

import sys

from . import foundry, proxy

PROGRAM = "foundry-local-proxy"


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    account = foundry.command_help(PROGRAM)
    local = proxy.command_help(PROGRAM)

    if argv and argv[0] in account:
        return foundry.main(argv, program=PROGRAM)
    if argv and argv[0] in local:
        return proxy.main(argv, program=PROGRAM)

    asked = argv[:1] in (["-h"], ["--help"])
    output = sys.stdout if asked else sys.stderr
    if argv and not asked:
        print(f"{PROGRAM}: unknown command: {argv[0]}", file=output)

    print(f"usage: {PROGRAM} COMMAND [OPTIONS]", file=output)
    for title, commands in (
        ("Set up, and manage the Azure account", account),
        ("Run and use the proxy", local),
    ):
        print(f"\n{title}:", file=output)
        for name, summary in commands.items():
            print(f"  {name:<18}{summary}", file=output)

    print(f"\n'{PROGRAM} COMMAND --help' lists the options.", file=output)
    return 0 if asked else 2


if __name__ == "__main__":
    sys.exit(main())
